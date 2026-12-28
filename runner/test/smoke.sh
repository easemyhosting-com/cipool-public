#!/bin/sh
# Smoke test for the CIPool runner image. Needs Docker; no GitHub token, and the container gets no network.
# Usage: runner/test/smoke.sh SMOKE_IMAGE
# SMOKE_IMAGE is the Dockerfile's `smoke` target (docker build --target smoke runner), which is the release image
# with runner/test/stub-listener.sh in place of the runner listener.
#
# Starts the image the way cipool/machines.py Executor.start does (same flags, JIT config on stdin), with a writable root and
# with both kinds of read-only scratch, then checks: the stub got the config via ACTIONS_RUNNER_INPUT_JITCONFIG,
# no /proc/*/cmdline in the container and no host `ps` line holds it, `docker inspect` does not show it, the process
# is non-root, the wrapper reports the container's counters on stdout and passes a stop signal on, and bad input or none in time fails closed before the listener starts. Simulated: no real runner or GitHub involved.
set -eu
image=${1:?usage: smoke.sh SMOKE_IMAGE}
FAKE_JIT=Q0lQT09MLVNNT0tFLUZBS0UtSklULUNPTkZJRy1OT1QtQS1TRUNSRVQ=
NEEDLE='Q0lQT09MLVNNT0tFLUZBS0UtSklULUNPTkZJRy1OT1QtQS1TRUNSRV[Q]'
user=${CIPOOL_SMOKE_USER:-1001:1001}
name=cipool-smoke-$$
work=${RUNNER_TEMP:-$HOME/.cache}/cipool-smoke-$$
failures=0

pass() { echo "ok   $1"; }
fail() { echo "FAIL $1"; failures=$((failures + 1)); }

mkdir -p "$work"
trap 'rm -rf "$work"; docker rm -f -v "$name" >/dev/null 2>&1 || true' EXIT
out=$work/out

# The controller's flags (Executor.start), plus no network. $extra adds the read_only_root flags for one run.
# --log-driver none is kept, so the stub's output comes back only over the attached stream.
extra=
run_runner() {
    # shellcheck disable=SC2086 # $extra is a list of flags
    docker run -i --rm --name "$name" --network none \
        --user "$1" --memory 512m --cpus 1.5 --pids-limit 1024 --security-opt no-new-privileges --cap-drop ALL --log-driver none \
        $extra --entrypoint /usr/local/bin/cipool-runner "$image"
}

# The flags Executor.start adds for [runner] read_only_root = true (tmpfs_size "1g"), for the image's 1001:1001.
scratch=rw,exec,nosuid,nodev,size=1g
owned=$scratch,uid=1001,gid=1001,mode=0700
RO_FLAGS="--read-only --env HOME=/home/runner/_home --tmpfs /tmp:$scratch,mode=1777
    --tmpfs /home/runner/_work:$owned --tmpfs /home/runner/_diag:$owned --tmpfs /home/runner/_home:$owned
    --tmpfs /home/runner/.cipool:$owned"

# 1. Valid input: the stub must see the config and pass its checks, and the host must not see the config.
printf '%s\n' "$FAKE_JIT" > "$work/valid"
disk_mounts() {
    docker inspect --format '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}' "$name" > "$work/mounts"
    [ "$(grep -c . "$work/mounts")" = 5 ] || fail "expected five disk volumes"
    docker exec "$name" sh -ec '
        test "$(stat -c %a /tmp)" = 1777
        for path in /home/runner/_work /home/runner/_diag /home/runner/_home /home/runner/.cipool; do
            test "$(stat -c %a:%u:%g "$path")" = "700:$(id -u):$(id -g)"
        done' || fail "disk scratch permissions"
}
check_removed() {
    for attempt in 1 2 3 4 5; do
        docker volume ls -q > "$work/remaining"
        if ! grep -Fxq -f "$work/mounts" "$work/remaining"; then pass "$1: volumes removed"; return; fi
        sleep 1
    done
    fail "$1: disk volumes remain"
}
valid_run() {
    label=$1
    run_runner "$user" < "$work/valid" > "$work/stdout" 2> "$out" &
    pid=$!
    seen=0
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
        if [ "$(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null || true)" = true ]; then seen=1; break; fi
        sleep 0.2
    done
    if [ "$seen" = 1 ]; then
        if [ "$label" = disk ]; then disk_mounts; fi
        if docker inspect "$name" | grep -q "$NEEDLE"; then fail "$label: docker inspect shows the config"; else
            pass "$label: docker inspect does not show the config"; fi
        if pgrep -f "$NEEDLE" >/dev/null 2>&1; then fail "$label: host ps shows the config"; else
            pass "$label: host ps does not show the config"; fi
    else
        fail "$label: container never reached the running state"
    fi
    if wait "$pid"; then pass "$label: listener stub exited 0"; else fail "$label: listener stub exited non-zero"; fi
    sed 's/^/    /' "$out"
    if grep -q '^stub: FAIL' "$out"; then fail "$label: stub checks"
    elif grep -q '^stub: ok' "$out"; then pass "$label: stub checks"
    else fail "$label: no stub output on the attached stream"; fi
    sed 's/^/    /' "$work/stdout"
    check_usage "$label"
}
# stdout must hold the usage line and nothing else, with the limits set above and non-zero use (cgroup v2, Linux 5.19+).
# Memory pressure and peak swap (Linux 6.5+) depend on the host's kernel, so the line may lack them.
check_usage() {
    expected='cipool-usage v=1 memory_peak=[1-9][0-9]* memory_limit=536870912 memory_shmem=[0-9]+ oom_kills=0'
    expected="$expected cpu_usec=[1-9][0-9]* throttled_usec=[0-9]+ cpu_limit_milli=1500"
    expected="$expected( memory_stall_usec=[0-9]+)? memory_limit_hits=[0-9]+( swap_peak=[0-9]+)?"
    if [ "$(wc -l < "$work/stdout")" -eq 1 ] && grep -Eq "^$expected\$" "$work/stdout"
    then pass "$1: stdout is one usage line"; else fail "$1: stdout is one usage line"; fi
}
valid_run default
if grep -q '^stub: info root is writable' "$out"; then pass "default: root is writable"; else
    fail "default: root is writable"; fi
extra=$RO_FLAGS
valid_run read-only
if grep -q '^stub: info root is read-only' "$out"; then pass "read-only: root is read-only"; else
    fail "read-only: root is read-only"; fi
extra="--read-only --env HOME=/home/runner/_home --volume /tmp --volume /home/runner/_work
    --volume /home/runner/_diag --volume /home/runner/_home --volume /home/runner/.cipool"
valid_run disk
check_removed "normal exit"
# Keep a second container running until forced removal, independent of listener timing.
# shellcheck disable=SC2086
docker run -d --rm --name "$name" --network none --user "$user" --cap-drop ALL --security-opt no-new-privileges \
    $extra --entrypoint /bin/sleep "$image" 60 >/dev/null
disk_mounts
docker rm -f -v "$name" >/dev/null
check_removed "forced stop"
if grep -q '^stub: info root is read-only' "$out"; then pass "disk: root is read-only"; else
    fail "disk: root is read-only"; fi
extra=

# The runtime's stop signal reaches the listener through the wrapper, which still reports and keeps the exit status.
: > "$out" # the wait below must not match the previous run's output
run_runner "$user" < "$work/valid" > "$work/stdout" 2> "$out" &
pid=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
    if grep -q '^stub: info' "$out"; then break; fi
    sleep 0.2
done
docker kill --signal TERM "$name" >/dev/null 2>&1 || true
code=0
wait "$pid" || code=$?
if [ "$code" = 143 ]; then pass "stop signal: the listener got it"; else
    fail "stop signal: the listener got it (exit $code)"; fi
check_usage "stop signal"

# A job that leaves the container at its process limit: the report is still printed and the exit status kept.
extra="--pids-limit 40 --env CIPOOL_SMOKE_FILL=1"
code=0
run_runner "$user" < "$work/valid" > "$work/stdout" 2> "$out" || code=$?
if [ "$code" = 7 ]; then pass "process limit: the exit status is kept"; else
    fail "process limit: the exit status is kept (exit $code)"; fi
check_usage "process limit"
extra=

# 2. Bad input must fail closed: exit 64, listener never started, input never echoed.
expect_reject() {
    label=$1 input=$2 as=${3:-$user}
    set +e
    run_runner "$as" < "$input" > "$out" 2>&1
    code=$?
    set -e
    if [ "$code" = 64 ] && ! grep -q '^stub:' "$out"; then pass "rejects $label"; else
        fail "rejects $label (exit $code)"; sed 's/^/    /' "$out"; fi
    if grep -q "$NEEDLE" "$out"; then fail "error output for $label echoes the input"; fi
}
: > "$work/none";                                expect_reject "no input" "$work/none"
printf '\n' > "$work/empty";                     expect_reject "an empty line" "$work/empty"
printf '   \t \n' > "$work/blank";               expect_reject "a whitespace-only line" "$work/blank"
printf '%s extra\n' "$FAKE_JIT" > "$work/two";   expect_reject "two tokens" "$work/two"
printf '%s\r\n' "$FAKE_JIT" > "$work/crlf";      expect_reject "a trailing CR" "$work/crlf"
printf ' %s\n' "$FAKE_JIT" > "$work/lead";       expect_reject "leading whitespace" "$work/lead"
head -c 65537 /dev/zero | tr '\0' A > "$work/big"; printf '\n' >> "$work/big"
expect_reject "input over 64 KiB" "$work/big"
expect_reject "running as root" "$work/valid" 0:0

# 3. A controller that never sends the config: stdin stays open and silent, and the runner must exit by itself.
extra="--env CIPOOL_JIT_WAIT_S=3"
mkfifo "$work/silent"
sleep 60 > "$work/silent" &
holder=$!
started=$(date +%s)
expect_reject "stdin that stays silent" "$work/silent"
took=$(($(date +%s) - started))
kill "$holder" 2>/dev/null || true
if grep -q 'within 3 seconds' "$out" && [ "$took" -lt 30 ]; then pass "silent stdin: the runner exited by itself"; else
    fail "silent stdin: the runner exited by itself (${took}s)"; fi
extra=

if [ "$failures" -ne 0 ]; then echo "$failures check(s) failed"; exit 1; fi
echo "all runner image smoke checks passed"
