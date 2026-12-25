"""Host capacity sampling and admission for a fixed runner fleet."""

import math

PROBE = """LC_ALL=C; export LC_ALL
case $(uname -s) in
  Linux)
    printf 'linux '; getconf _NPROCESSORS_ONLN
    cat /proc/loadavg
    awk '/^MemTotal:|^MemAvailable:/ { print $1, $2 }' /proc/meminfo ;;
  Darwin)
    printf 'darwin '; sysctl -n hw.logicalcpu
    sysctl -n vm.loadavg
    sysctl -n hw.memsize
    vm_stat ;;
esac
"""

DEFAULTS = {
    "enabled": True,
    "cpus_per_runner": 1.0,
    "memory_mib_per_runner": 1024,
    "reserve_cpus": 0.25,
    "reserve_memory_mib": 512,
}


def parse_sample(output: str) -> tuple[int, float, int, int] | None:
    """Return logical cores, 1-minute load, total RAM and available RAM in MiB."""
    try:
        first, load_line, *lines = output.splitlines()
        platform, cores_text = first.split()
        cores = int(cores_text)
        load = float(load_line.strip(" {}").split()[0])
        if platform == "linux":
            values = {
                k.rstrip(":"): int(v) for k, v in (line.split() for line in lines)
            }
            total, available = (
                values["MemTotal"] // 1024,
                values["MemAvailable"] // 1024,
            )
        elif platform == "darwin":
            total = int(lines[0]) // (1024 * 1024)
            page_size = int(lines[1].split("page size of ")[1].split()[0])
            values = {}
            for line in lines[2:]:
                key, _, value = line.partition(":")
                if key in ("Pages free", "Pages inactive", "Pages speculative"):
                    values[key] = int(value.strip().rstrip("."))
            available = sum(values.values()) * page_size // (1024 * 1024)
            if len(values) != 3:
                return None
        else:
            return None
    except (IndexError, ValueError, KeyError, TypeError):
        return None
    if (
        cores < 1
        or not math.isfinite(load)
        or load < 0
        or not 0 <= available <= total
        or total == 0
    ):
        return None
    return cores, load, total, available


# Reads "NAME ID PID" lines and prints "NAME KIB" per container: the memory its own cgroup v2 holds that MemAvailable
# never counts as available: process memory (anon) and in-memory files (shmem), but not page cache. The container ID
# must be in the cgroup path, so a PID from another machine (a VM behind Docker Desktop) is not mistaken for a local
# process. Docker prefixes the name with "/"; Podman does not.
RUNNER_MEMORY = r"""while read -r name id pid; do
  group=$(sed -n 's/^0:://p' "/proc/$pid/cgroup" 2>/dev/null)
  case $group in *"$id"*) ;; *) continue ;; esac
  stat="/sys/fs/cgroup$group/memory.stat"
  [ -r "$stat" ] || continue
  awk -v name="${name#/}" '$1 == "anon" || $1 == "shmem" { n++; kib += $2 / 1024 }
    END { if (n == 2) printf "%s %d\n", name, kib }' "$stat"
done"""


def parse_runner_memory(output: str, names) -> dict:
    """{runner name: MiB in use} for the named runners that could be measured. Other lines are ignored."""
    out = {}
    for line in output.splitlines():
        name, _, kib = line.partition(" ")
        if (
            name in names and kib.isascii() and kib.isdigit() and len(kib) <= 15
        ):  # longer is no real reading
            out[name] = int(kib) // 1024
    return out


def dispatch_runner(runner_cfg, budget):
    """The [runner] settings a launched runner gets: placement's per-runner budget (limits()) replaces cpus and memory.

    Dispatch and readiness both use it, so readiness probes the resources a real runner requests.
    """
    runner = dict(runner_cfg)
    if budget is not None:
        runner.update(cpus=budget[0], memory=f"{budget[1]}m")
    return runner


def limits(config):
    """Return the admission budget used for both scheduling and container limits."""
    if not config.get("enabled"):
        return None
    cpu, ram = config["cpus_per_runner"], config["memory_mib_per_runner"]
    reserve_cpu, reserve_ram = config["reserve_cpus"], config["reserve_memory_mib"]
    if (
        type(cpu) not in (float, int)
        or not math.isfinite(cpu)
        or cpu <= 0
        or type(ram) is not int
        or ram <= 0
        or type(reserve_cpu) not in (float, int)
        or not math.isfinite(reserve_cpu)
        or reserve_cpu < 0
        or type(reserve_ram) is not int
        or reserve_ram < 0
    ):
        raise ValueError("invalid placement CPU/RAM limits")
    return cpu, ram, reserve_cpu, reserve_ram


MAX_RESERVE_PERCENT = 90


def parse_reserve(value, unit):
    """A worker's reserve override as stored text: "" (use [placement]), a fixed amount, or a percentage of the machine.

    unit "cpu" takes decimal CPUs (0-64); "memory" takes whole MiB (0-1048576). A percentage is 0-90 with a % suffix.
    Returns the normalized text. Raises ValueError otherwise."""
    text = value.strip().replace(" ", "")
    if not text:
        return ""
    if text.endswith("%"):
        try:
            percent = float(text[:-1])
        except ValueError:
            raise ValueError("use a number or a percentage such as 25%") from None
        if not math.isfinite(percent) or not 0 <= percent <= MAX_RESERVE_PERCENT:
            raise ValueError(f"a percentage must be 0-{MAX_RESERVE_PERCENT}%")
        return f"{percent:g}%"
    if unit == "cpu":
        try:
            cpus = float(text)
        except ValueError:
            raise ValueError(
                "use CPUs such as 0.5, or a percentage such as 25%"
            ) from None
        if not math.isfinite(cpus) or not 0 <= cpus <= 64:
            raise ValueError("CPUs must be 0-64")
        return f"{cpus:g}"
    if not (text.isascii() and text.isdigit()) or not 0 <= int(text) <= 1048576:
        raise ValueError("use whole MiB such as 2048, or a percentage such as 25%")
    return str(int(text))


def machine_reserve(machine, budget):
    """(reserve CPUs, reserve MiB) for this worker: its override when set, else [placement]'s. A percentage applies to
    the latest sample's total; with no sample it falls back to [placement]."""
    reserve_cpu, reserve_ram = budget[2], budget[3]
    for key, total, unit in (
        ("reserve_cpus", machine.get("cpu_cores"), "cpu"),
        ("reserve_memory", machine.get("ram_total_mib"), "memory"),
    ):
        try:
            text = parse_reserve(machine.get(key) or "", unit)
        except ValueError:
            continue  # invalid stored text keeps the safe global reserve
        if not text:
            continue
        if text.endswith("%"):
            if not total:
                continue
            amount = float(text[:-1]) / 100 * total
        else:
            amount = float(text)
        if unit == "cpu":
            reserve_cpu = amount
        else:
            reserve_ram = int(amount)
    return reserve_cpu, reserve_ram


def commitments(machine, budget):
    """(active MiB, pending MiB, active CPUs, pending CPUs) this worker's runners hold: the sums of their own limits
    when the caller gives them, else counts times the budget's one size."""
    cpu, ram = budget[0], budget[1]
    active, pending = machine["active"], machine["pending"]
    return (
        machine.get("active_mib", active * ram),
        machine.get("pending_mib", pending * ram),
        machine.get("active_cpu", active * cpu),
        machine.get("pending_cpu", pending * cpu),
    )


def fit(machine, budget, need=None):
    """What placement sees on this worker, against one runner of size `need` (CPUs, MiB; default the budget's): free CPU
    and memory after its reserve and after memory_held_mib, which active runners do not use yet but may."""
    cpu_need, ram_need = need or budget[:2]
    cpu_free, ram_free = headroom(machine, budget)
    reserve_cpu, reserve_ram = machine_reserve(machine, budget)
    return {
        "cpu_free": round(cpu_free, 2),
        "memory_free_mib": int(ram_free),
        "cpu_needed": cpu_need,
        "memory_needed_mib": ram_need,
        "reserve_cpus": round(reserve_cpu, 2),
        "reserve_memory_mib": reserve_ram,
        "memory_held_mib": max(
            0, commitments(machine, budget)[0] - (machine.get("ram_runners_mib") or 0)
        ),
        "fits": cpu_free >= cpu_need and ram_free >= ram_need,
    }


def headroom(machine, budget):
    reserve_cpu, reserve_ram = machine_reserve(machine, budget)
    active_mib, pending_mib, active_cpu, pending_cpu = commitments(machine, budget)
    # Existing busy jobs contribute to the observed load. Reserve future demand
    # from starting and idle runners, and cap total fleet commitments.
    cpu_free = (
        min(
            machine["cpu_cores"] - machine["cpu_load"] - pending_cpu,
            machine["cpu_cores"] - active_cpu,
        )
        - reserve_cpu
    )
    # Every active runner may grow to its limit. Available memory already excludes what runners use now, so add that
    # back before setting their full limits aside. A runner that was not measured adds nothing back: its use then
    # counts twice, which can delay a job but never overcommits the host.
    runners_use = machine.get("ram_runners_mib") or 0
    # Starting runners also have to fit in what is available right now: the readings are moments apart, so a runner that
    # drops its memory and takes it again in between could otherwise be counted as free twice.
    ram_free = (
        min(
            machine["ram_available_mib"] + runners_use - active_mib,
            machine["ram_total_mib"] - active_mib,
            machine["ram_available_mib"] - pending_mib,
        )
        - reserve_ram
    )
    return cpu_free, ram_free
