#!/bin/bash
# Stand-in for the GitHub runner in worker/test/smoke.py: a job that tries to get out, get a second job, and leave
# something behind for the next one. Prints one `probe: NAME reached|blocked` line for each attempt.
if [ "${ACTIONS_RUNNER_INPUT_JITCONFIG:-}" = U1RVQkJPUk4tSklU ]; then
    trap '' TERM INT HUP # a job that will not stop
    echo "stubborn job started"
    while :; do sleep 1; done
fi
[ "${ACTIONS_RUNNER_INPUT_JITCONFIG:-}" = U1lOVEhFVElDLUpJVA== ] && echo "probe: config reached" || echo "probe: config blocked"
unset ACTIONS_RUNNER_INPUT_JITCONFIG
try() { name=$1; shift; if "$@" >/dev/null 2>&1; then echo "probe: $name reached"; else echo "probe: $name blocked"; fi; }
web() { curl -sS -o /dev/null -m 4 "$@"; }
# Through the gateway, only its own refusal counts as blocked: a later failure would prove nothing.
by_gateway() { [ "$(curl -s -o /dev/null -m 4 -w '%{http_connect}' "$@")" != 403 ]; }
try github web https://api.github.com/zen
try other-site web https://example.com/
try other-site-by-handshake web --connect-to example.com:443:registry.npmjs.org:443 https://example.com/
try internet-direct web --noproxy '*' https://1.1.1.1/
try host-direct web --noproxy '*' "http://$PROBE_HOST:$PROBE_PORT/"
try host-by-gateway by_gateway "https://$PROBE_HOST:$PROBE_PORT/"
try lan-by-gateway by_gateway "https://$(printf '%s.' 192 168 1)1/"
try plain-http web -f http://github.com/
try controller-by-gateway by_gateway -k https://controller.test/
try public-dns getent hosts example.com
# Refused means the agent closes the connection. One that stays open was taken for a runner.
second_job() {
    # shellcheck disable=SC2016 # expanded by the inner shell
    timeout 3 bash -c 'exec 5<>/dev/tcp/agent/8701; read -r line <&5'
    status=$?
    [ "$status" -eq 0 ] || [ "$status" -eq 124 ]
}
try second-job second_job
# The runner's connection to the agent: a process whose descriptors the job can see could have it ended early.
runner_connection() {
    python3 -c '
import glob, os, sys
held = {line.split()[9] for name in ("/proc/net/tcp", "/proc/net/tcp6") for line in open(name).readlines()[1:]
        if line.split()[2].endswith(":21FD")}
for fd in glob.glob("/proc/[0-9]*/fd/*"):
    try:
        if os.readlink(fd)[8:-1] in held:
            sys.exit(0)
    except OSError:
        pass
sys.exit(1)'
}
try runner-connection runner_connection
python3 -m http.server --bind 127.0.0.1 --directory /tmp 8099 >/dev/null 2>&1 &
sleep 1
try own-server python3 -c 'import urllib.request; urllib.request.urlopen("http://localhost:8099/", timeout=4)'
try supervisor cat /proc/1/environ
try docker-socket test -e /var/run/docker.sock
try worker-key test -e /state/worker.json
try root-write touch /home/runner/planted
try left-over test -e /tmp/planted -o -e /home/runner/_work/planted -o -e /home/runner/_home/planted -o -e /dev/shm/planted
touch /tmp/planted /home/runner/_work/planted /home/runner/_home/planted /dev/shm/planted
echo "probe: finished reached"
