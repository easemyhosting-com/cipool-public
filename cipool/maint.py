"""Fleet maintenance and workflow contract helper."""
import difflib, json, re, shlex

from . import live
from .machines import Executor, executor_for, validate_runner_config

CONTRACT = "${{ fromJSON((contains(fromJSON('[\"push\",\"workflow_dispatch\"]'), github.event_name) && startsWith(vars.CI_RUNNER, '[') && vars.CI_RUNNER) || '%s') }}"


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


def patch(text):
    """Replace plain `runs-on: ubuntu-*` with the routing contract. Returns (new_text, changed_line_numbers)."""
    out, changed = [], []
    for i, line in enumerate(text.splitlines(), 1):
        if classify(line) == "hosted-linux":
            m = RUNS_ON.match(line)
            runner = m.group(2).strip().strip("'\"")
            line = m.group(1) + CONTRACT % json.dumps(runner)
            changed.append(i)
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), changed


def diff(old, new, name="workflow"):
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{name}", f"b/{name}"))
