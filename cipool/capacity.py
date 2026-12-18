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


def headroom(machine, budget):
    cpu, ram, reserve_cpu, reserve_ram = budget
    active, pending = machine["active"], machine["pending"]
    # Existing busy jobs contribute to the observed load. Reserve future demand
    # from starting and idle runners, and cap total fleet commitments.
    cpu_free = (
        min(
            machine["cpu_cores"] - machine["cpu_load"] - pending * cpu,
            machine["cpu_cores"] - active * cpu,
        )
        - reserve_cpu
    )
    ram_free = (
        min(
            machine["ram_available_mib"] - pending * ram,
            machine["ram_total_mib"] - active * ram,
        )
        - reserve_ram
    )
    return cpu_free, ram_free
