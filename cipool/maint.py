"""Fleet maintenance and workflow contract helper."""
import difflib, json, re, shlex

from . import live
from .machines import Executor, executor_for, validate_runner_config

# The events CIPool starts runners for (engine.TRUSTED_EVENTS), as a workflow tests them, and the other forms in use:
# without `schedule`, from before scheduled runs were pooled, and the onboarding skill's. patch() recognises them all.
EVENTS = "contains(fromJSON('[\"push\",\"workflow_dispatch\",\"schedule\"]'), github.event_name)"
OTHER_EVENTS = ("contains(fromJSON('[\"push\",\"workflow_dispatch\"]'), github.event_name)",
              "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')",
              "(github.event_name == 'push' || github.event_name == 'workflow_dispatch' || github.event_name == 'schedule')")
CONTRACT = "${{ fromJSON((" + EVENTS + " && startsWith(vars.CI_RUNNER, '[') && vars.CI_RUNNER) || '%s') }}"

# The same contract plus a label only this job asks for, so CIPool can start a runner that no other job can take. It names
# the run, its attempt, the job and the matrix copy. github.job is not available in runs-on, so the job ID is written out.
EXACT_CONTRACT = ("${{ fromJSON((" + EVENTS + " && "
                  "startsWith(vars.CI_RUNNER, '[') && format('[\"{0}\",\"cipool-job-{1}-{2}-%s-{3}\"]', "
                  "join(fromJSON(vars.CI_RUNNER), '\",\"'), github.run_id, github.run_attempt, strategy.job-index)) || '%s') }}")


# The own-label contract: on the pool the job asks for nothing but its own label, so a small runner registered with only
# that label can be taken by no other job (docs/SIZING.md#labels). Needs a controller that knows the contract.
OWN_CONTRACT = ("${{ fromJSON((" + EVENTS + " && "
                "startsWith(vars.CI_RUNNER, '[') && format('[\"cipool-job-{0}-{1}-%s-{2}\"]', "
                "github.run_id, github.run_attempt, strategy.job-index)) || '%s') }}")


# --- maintenance ---------------------------------------------------------------
def maintain(db, cfg, run, apply=False, machine=None):
    """Report disk and runner image state per machine. With apply: pull the runner image and prune.

    A pulled image is used by the NEXT runner container started; containers already running finish their
    job on the old image (they are ephemeral, so the fleet converges on its own). Nothing here touches
    running containers.
    """
    out = []
    image = cfg["runner"].get("image")
    if apply:
        try:
            validate_runner_config(cfg["runner"])
        except ValueError:
            # Pull only the image live dispatch would accept: a digest pin cannot be swapped upstream.
            return [{"machine": "fleet", "disk": "", "docker": "", "actions": ["configure a pinned runner image first"]}]
    for m in db.q("SELECT * FROM machines WHERE enabled=1 AND online=1"):
        if machine and m["name"] != machine:
            continue
        try:
            ex = executor_for(m, cfg["runner"], run)
        except ValueError:
            ex = None
        if not isinstance(ex, Executor):
            # Disk and image maintenance is Docker-only; a cluster pulls and garbage-collects images itself.
            continue
        row = {"machine": m["name"], "actions": []}
        try:
            ex.docker_binding = live.worker_binding(db, m["name"])
            if ex.docker_binding and ex.engine != "docker":
                raise ValueError("Approved Docker worker changed runtime")
        except ValueError:
            out.append({**row, "disk": "", "docker": "Docker approval invalid. Verify worker readiness."})
            continue
        r = ex._wrap("df -h / | tail -1")
        row["disk"] = (r.stdout or r.stderr).strip()[:120]
        r = ex.container_command("system df --format '{{.Type}}: {{.Size}} (reclaimable {{.Reclaimable}})'")
        row["docker"] = (r.stdout or r.stderr).strip().replace("\n", "; ")[:200]
        if apply:
            for label, cmd in (("pull image", f"pull {shlex.quote(image)}"),
                               ("remove dead runner containers", "container prune -f --filter label=cipool=1")):
                rr = ex.container_command(cmd, timeout=600)
                row["actions"].append(f"{label}: {'ok' if rr.returncode == 0 else 'failed: ' + (rr.stderr or '').strip()[:80]}")
        out.append(row)
    return out


# --- workflow contract -----------------------------------------------------------
RUNS_ON = re.compile(r"^(\s*runs-on:\s*)(.*?)\s*$")


KEY = re.compile(r"""^( *)(["']?)([^\s"':#-][^"':#]*?)\2 *:(?:\s|$)""")
JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,99}")  # longer ones would not fit queue_rules.EXACT_LABEL
# Contract lines that patching may upgrade, with any of the event tests CIPool or the onboarding skill has written.
def _any_events(pattern):
    return pattern.replace(re.escape(EVENTS), "(?:" + "|".join(map(re.escape, (EVENTS, *OTHER_EVENTS))) + ")")


STANDARD = re.compile(_any_events(re.escape(CONTRACT)).replace("%s", '"(ubuntu-[a-z0-9.]+)"'))
def _with_job(contract):
    return re.compile(_any_events(re.escape(contract)).replace(re.escape("%s"), "([A-Za-z0-9_-]+)", 1)
                      .replace(re.escape("'%s'"), "'\"(ubuntu-[a-z0-9.]+)\"'"))


EXACT, OWN = _with_job(EXACT_CONTRACT), _with_job(OWN_CONTRACT)


def classify(line):
    m = RUNS_ON.match(line)
    if not m:
        return None
    v = m.group(2).strip().strip("'\"")
    if "vars.CI_RUNNER" in m.group(2):
        return "routed"
    if re.fullmatch(r"ubuntu-(?:latest|[0-9]{2}\.[0-9]{2})", v):
        return "hosted-linux"
    return "other"   # matrix, windows, macos, self-hosted labels: left alone on purpose


def lint(text):
    rows = []
    for i, line in enumerate(text.splitlines(), 1):
        c = classify(line)
        if c:
            rows.append({"line": i, "kind": c, "text": line.strip()})
    return rows


def patch(text, exact=False, own=False):
    """Replace plain `runs-on: ubuntu-*` with the routing contract. Returns (new_text, changed_line_numbers).

    exact uses EXACT_CONTRACT and own uses OWN_CONTRACT. Each also upgrades lines that hold an earlier contract, or its own
    without `schedule`; without either, standard lines gain `schedule`. A runs-on line whose job ID cannot be read is left
    alone by exact and own."""
    out, changed = [], []
    parents = []  # (indent, key) of the mappings around the current line
    for i, line in enumerate(text.splitlines(), 1):
        key = KEY.match(line)
        if line.strip() and not line.lstrip().startswith("#"):
            # Any other line at a mapping's indent also ends it, so its key is never taken for a later job's.
            indent = len(line) - len(line.lstrip())
            parents = [p for p in parents if p[0] < indent]
        kind = classify(line)
        m = RUNS_ON.match(line)
        runner = None
        if kind == "hosted-linux":
            runner = m.group(2).strip().strip("'\"")
        elif kind == "routed":
            forms = (STANDARD, EXACT, OWN) if own else (STANDARD, EXACT) if exact else (STANDARD,)
            held = next(filter(None, (form.fullmatch(m.group(2)) for form in forms)), None)
            if held and (exact or own or "schedule" not in m.group(2)):
                runner = held.group(held.lastindex)
        if runner and (exact or own):
            job = parents[1][1] if len(parents) == 2 and parents[0] == (0, "jobs") else None
            if job and JOB_ID.fullmatch(job):
                new = m.group(1) + (OWN_CONTRACT if own else EXACT_CONTRACT) % (job, json.dumps(runner))
                if new != line:
                    changed.append(i)
                line = new
        elif runner:
            line = m.group(1) + CONTRACT % json.dumps(runner)
            changed.append(i)
        if key:
            parents.append((indent, key.group(3)))
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), changed


def diff(old, new, name="workflow"):
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{name}", f"b/{name}"))
