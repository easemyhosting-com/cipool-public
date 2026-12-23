#!/bin/sh
# Test-only stand-in for /home/runner/bin/Runner.Listener, bind-mounted by runner/test/smoke.sh.
# It checks what the real listener would receive from cipool-runner and exits 0 only if every check passes.
# The config is fake: base64 of a marker string, not a GitHub credential.
FAKE_JIT=Q0lQT09MLVNNT0tFLUZBS0UtSklULUNPTkZJRy1OT1QtQS1TRUNSRVQ=
# grep for the config through a bracket expression, so grep's own argv never contains the literal value.
NEEDLE='Q0lQT09MLVNNT0tFLUZBS0UtSklULUNPTkZJRy1OT1QtQS1TRUNSRV[Q]'
got=${ACTIONS_RUNNER_INPUT_JITCONFIG:-}
# Like the real listener (CommandSettings.cs), drop the variable before starting anything, so children do not
# inherit it.
unset ACTIONS_RUNNER_INPUT_JITCONFIG

status=0
ok() { echo "stub: ok   $1"; }
bad() { echo "stub: FAIL $1"; status=1; }

if [ "$got" = "$FAKE_JIT" ]; then ok "config arrives in ACTIONS_RUNNER_INPUT_JITCONFIG"; else
    bad "config arrives in ACTIONS_RUNNER_INPUT_JITCONFIG"; fi
if [ "$#" -eq 1 ] && [ "$1" = run ]; then ok "argv is exactly: run"; else bad "argv is exactly: run"; fi
if [ "$(id -u)" != 0 ] && [ "$(id -g)" != 0 ]; then ok "runs as non-root"; else bad "runs as non-root"; fi
if [ "$(id -u)" = 1001 ]; then ok "runs as the image's runner uid 1001"; else bad "runs as the image's runner uid 1001"; fi
if [ "$(readlink /proc/self/fd/0)" = /dev/null ]; then ok "stdin is /dev/null"; else bad "stdin is /dev/null"; fi
if [ "$PPID" = 1 ]; then ok "the listener is a direct child of the wrapper"; else
    bad "the listener is a direct child of the wrapper"; fi
ignored=
while read -r key value; do
    if [ "$key" = SigIgn: ]; then ignored=$value; fi
done < /proc/$$/status
if [ -n "$ignored" ] && [ $((0x$ignored & 6)) -eq 0 ]; then ok "SIGINT and SIGQUIT are not ignored"; else
    bad "SIGINT and SIGQUIT are not ignored"; fi
if cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\0' '\n' | grep -q "$NEEDLE"; then
    bad "no process argv contains the config"; else ok "no process argv contains the config"; fi
found=0
for e in /proc/[0-9]*/environ; do
    # The kernel keeps this listener's exec-time environment (documented residual exposure). The wrapper, PID 1, is
    # checked: its environment must not hold the config.
    [ "$e" = "/proc/$$/environ" ] && continue
    if tr '\0' '\n' < "$e" 2>/dev/null | grep -q "$NEEDLE"; then found=1; fi
done
if [ "$found" = 0 ]; then ok "no other process environ holds the config"; else
    bad "no other process environ holds the config"; fi

# The listener writes the decoded JIT config through these symlinks (runner/Dockerfile); cipool-runner creates targets.
state_ok=1
for f in .runner .credentials .credentials_rsaparams; do
    { [ -L "/home/runner/$f" ] && [ -f "/home/runner/$f" ] && [ -w "/home/runner/$f" ]; } 2>/dev/null || state_ok=0
done
if [ "$state_ok" = 1 ]; then ok "the runner's state files exist and are writable"; else
    bad "the runner's state files exist and are writable"; fi
dirs_ok=1
for d in /tmp /home/runner/_work /home/runner/_diag "$HOME"; do
    { touch "$d/.cipool-smoke" && rm "$d/.cipool-smoke"; } 2>/dev/null || dirs_ok=0
done
if [ "$dirs_ok" = 1 ]; then ok "/tmp, _work, _diag and HOME are writable"; else
    bad "/tmp, _work, _diag and HOME are writable"; fi
# touch, not `: >`: a failed redirection on a special builtin exits a POSIX shell.
if touch /home/runner/.cipool-root-probe 2>/dev/null; then rm -f /home/runner/.cipool-root-probe
    echo "stub: info root is writable"; else echo "stub: info root is read-only"; fi

# Leave the container at its process limit, as a job with runaway children can: a process that takes every free slot.
if [ -n "${CIPOOL_SMOKE_FILL:-}" ]; then
    python3 -c '
import os, time
while True:
    try:
        if os.fork() == 0:
            time.sleep(60)
            os._exit(0)
    except OSError:
        pass  # try again at once, to take the slot this listener frees when it exits
' &
    # Exit 7 only once the kernel has refused a fork (pids.events). Builtins only: this shell cannot fork by then either.
    tries=0
    while [ "$tries" -lt 1000000 ]; do
        tries=$((tries + 1))
        read -r key refused < /sys/fs/cgroup/pids.events || break
        if [ "$key" = max ] && [ "$refused" -gt 0 ]; then exit 7; fi
    done
    bad "the process limit was reached"
    exit 1
fi

# Give smoke.sh time to look at the container from the host (docker inspect, ps) while it runs.
sleep 4
exit "$status"
