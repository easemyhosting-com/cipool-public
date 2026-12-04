#!/bin/sh
# Smoke test for the CIPool controller image (the repository root Dockerfile). Needs Docker; no GitHub credentials,
# no config file, and the container gets no network.
# Usage: deploy/docker/smoke.sh IMAGE
#
# Checks that the image runs as uid 10001, that `cipool --help` works, and that `cipool serve` starts in dry run
# with the hardening compose uses (read-only root, all capabilities dropped) and answers /healthz on loopback.
# This proves the image starts; it says nothing about GitHub, Tailscale or workers.
set -eu
image=${1:?usage: smoke.sh IMAGE}
name=cipool-controller-smoke-$$
failures=0

pass() { echo "ok   $1"; }
fail() { echo "FAIL $1"; failures=$((failures + 1)); }
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if [ "$(docker image inspect --format '{{.Config.User}}' "$image")" = 10001:10001 ]; then
  pass "image user is 10001:10001"
else
  fail "image user is not 10001:10001"
fi

if docker run --rm --network none "$image" --help | grep -q '^usage: cipool'; then
  pass "cipool --help"
else
  fail "cipool --help"
fi

if docker run --rm --network none --entrypoint kubectl "$image" version --client >/dev/null; then
  pass "kubectl starts offline"
else
  fail "kubectl cannot start"
fi

docker run -d --name "$name" --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp --tmpfs /data:uid=10001,gid=10001,mode=0700 "$image" serve --port 8787 >/dev/null

healthy=
for _ in $(seq 1 60); do
  if docker exec "$name" python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3)" 2>/dev/null; then
    healthy=1
    break
  fi
  sleep 1
done
if [ -n "$healthy" ]; then pass "serve answers /healthz"; else fail "serve did not answer /healthz"; fi

if [ "$(docker exec "$name" id -u)" = 10001 ]; then pass "serve runs as uid 10001"; else fail "serve is not uid 10001"; fi

if docker exec "$name" cipool status | grep -q '^mode: dry run'; then
  pass "fresh database starts in dry run"
else
  fail "fresh database is not in dry run"
fi

if [ "$failures" -ne 0 ]; then
  docker logs "$name" 2>&1 | tail -20
  echo "$failures check(s) failed"
  exit 1
fi
echo "all checks passed"
