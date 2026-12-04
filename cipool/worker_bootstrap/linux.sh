#!/bin/sh
# Prepare a Linux host as a cipool worker. Run as root on the worker: sudo sh cipool-worker.sh
# Creates a dedicated login, gives it Docker access and installs the controller's key, restricted.
# Safe to re-run: the controller key line is replaced, which is how you rotate it.
# Rootless Docker (opt-in, see docs/DOCKER.md): sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh
set -eu
WORKER_USER="${CIPOOL_WORKER_USER:-cipool}"
PUBKEY='__CIPOOL_PUBKEY__'
ALLOW_FROM='__CIPOOL_ALLOW_FROM__'

[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo sh $0" >&2; exit 1; }
command -v docker >/dev/null || { echo "Install Docker on this host first." >&2; exit 1; }

case "${CIPOOL_ROOTLESS:-0}" in
  0) ROOTLESS=0 ;;
  1) ROOTLESS=1 ;;
  *) echo "CIPOOL_ROOTLESS must be 0 or 1." >&2; exit 1 ;;
esac

# Rootless mode checks everything it needs before it changes anything on the host.
if [ "$ROOTLESS" = 1 ]; then
  fail() { echo "Rootless mode: $*" >&2; echo "Nothing was changed on this host." >&2; exit 1; }
  for c in loginctl systemctl newuidmap newgidmap setpriv gpasswd dockerd-rootless-setuptool.sh rootlesskit; do
    command -v "$c" >/dev/null 2>&1 || case "$c" in
      newuidmap|newgidmap) fail "$c not found. Install the uidmap package." ;;
      loginctl|systemctl) fail "$c not found. Rootless mode needs systemd and lingering." ;;
      setpriv) fail "setpriv not found. Install util-linux." ;;
      gpasswd) fail "gpasswd not found. Install the passwd (shadow) package." ;;
      *) fail "$c not found. Install Docker's docker-ce-rootless-extras package." ;;
    esac
  done
  command -v slirp4netns >/dev/null 2>&1 || command -v pasta >/dev/null 2>&1 \
    || fail "no user-mode network driver. Install slirp4netns (or passt, which provides pasta)."
  [ -f /sys/fs/cgroup/cgroup.controllers ] \
    || fail "cgroup v2 is not mounted at /sys/fs/cgroup. Boot with the unified hierarchy (systemd.unified_cgroup_hierarchy=1)."
  if [ -f /proc/sys/kernel/unprivileged_userns_clone ] && [ "$(cat /proc/sys/kernel/unprivileged_userns_clone)" != 1 ]; then
    fail "unprivileged user namespaces are off. Set kernel.unprivileged_userns_clone=1."
  fi
  if [ -f /proc/sys/user/max_user_namespaces ] && [ "$(cat /proc/sys/user/max_user_namespaces)" -eq 0 ]; then
    fail "user.max_user_namespaces is 0. Raise it (for example to 28633)."
  fi
  if [ -f /proc/sys/kernel/apparmor_restrict_unprivileged_userns ] \
      && [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1 ] \
      && ! grep -qs rootlesskit /etc/apparmor.d/* ; then
    fail "AppArmor restricts unprivileged user namespaces and has no rootlesskit profile. Add one (docs/DOCKER.md)."
  fi
  WORKER_UID=$(id -u "$WORKER_USER" 2>/dev/null || true)
  for f in /etc/subuid /etc/subgid; do
    # name:start:count or uid:start:count; rootless Docker needs at least 65536 subordinate IDs.
    if ! awk -F: -v u="$WORKER_USER" -v id="$WORKER_UID" \
        '($1 == u || (id != "" && $1 == id)) && $3 >= 65536 { ok = 1 } END { exit !ok }' "$f" 2>/dev/null; then
      next=$(cat /etc/subuid /etc/subgid 2>/dev/null | awk -F: 'BEGIN { n = 100000 } NF == 3 && $2 + $3 > n { n = $2 + $3 } END { print n }')
      fail "$WORKER_USER has no range of 65536 IDs in $f. Add one that no other line uses, for example:
  echo '$WORKER_USER:$next:65536' >> /etc/subuid; echo '$WORKER_USER:$next:65536' >> /etc/subgid"
    fi
  done
  # Ask the system daemon by its socket, not whatever context root uses, and fail closed if it cannot be asked.
  SYSTEM_PS=$(docker --host unix:///var/run/docker.sock ps -q --filter label=cipool=1 2>&1) \
    || fail "cannot query the system Docker daemon for runner containers: $SYSTEM_PS"
  if [ -n "$SYSTEM_PS" ]; then
    fail "cipool runner containers are still running on the system Docker daemon. Drain this worker first."
  fi
  case "$(uname -r)" in
    [0-4].*|5.[0-9].*|5.10.*) command -v fuse-overlayfs >/dev/null 2>&1 \
      || echo "WARNING: kernel older than 5.11 and no fuse-overlayfs: rootless Docker falls back to the slow vfs driver." >&2 ;;
  esac
fi

if ! id "$WORKER_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /bin/sh "$WORKER_USER"
  usermod -p '*' "$WORKER_USER"   # no password, but not locked (sshd may refuse locked accounts): key login only
fi
if [ "$ROOTLESS" = 1 ]; then
  # The system daemon's group is root-equivalent; rootless mode never grants it and removes an earlier grant.
  if id -nG "$WORKER_USER" | tr ' ' '\n' | grep -qx docker; then
    gpasswd -d "$WORKER_USER" docker >/dev/null
    echo "OK: removed $WORKER_USER from the docker group."
  fi
  WORKER_UID=$(id -u "$WORKER_USER")
  # Let the worker's user manager hand the cpu, memory and pids controllers to rootless Docker,
  # so --cpus, --memory and --pids-limit work. Scoped to this user only.
  DROPIN_DIR="/etc/systemd/system/user@$WORKER_UID.service.d"
  DELEGATE='[Service]
Delegate=cpu cpuset io memory pids'
  if [ "$(cat "$DROPIN_DIR/cipool-delegate.conf" 2>/dev/null || true)" != "$DELEGATE" ]; then
    mkdir -p "$DROPIN_DIR"
    printf '%s\n' "$DELEGATE" > "$DROPIN_DIR/cipool-delegate.conf"
    systemctl daemon-reload
    systemctl try-restart "user@$WORKER_UID.service" || true
    echo "OK: delegated cgroup controllers to $WORKER_USER's user manager."
  fi
else
  getent group docker >/dev/null || groupadd docker
  usermod -aG docker "$WORKER_USER"
fi

# Keep the worker's systemd user manager running between controller logins. Without this, every SSH login
# starts and stops it (worker session churn). Needs root, which this script already requires. Safe to re-run.
if command -v loginctl >/dev/null 2>&1; then
  if loginctl enable-linger "$WORKER_USER" 2>/dev/null; then
    echo "OK: lingering enabled for $WORKER_USER (loginctl enable-linger, run as root)."
  else
    echo "WARNING: loginctl enable-linger $WORKER_USER failed. Each SSH login will start and stop its user manager." >&2
  fi
else
  echo "Note: loginctl not found (no systemd-logind). Skipped enable-linger."
fi

HOME_DIR=$(getent passwd "$WORKER_USER" | cut -d: -f6)
OPTS="restrict"
[ -n "$ALLOW_FROM" ] && OPTS="restrict,from=\"$ALLOW_FROM\""
setpriv --reuid="$WORKER_USER" --regid="$(id -g "$WORKER_USER")" --init-groups \
  env HOME_DIR="$HOME_DIR" OPTS="$OPTS" PUBKEY="$PUBKEY" /bin/sh -s <<'AS_WORKER'
set -eu
# Everything inside the worker's home is written as the worker, never as root, so a symlink planted
# there can only redirect a write to a file the worker could already change.
umask 077
cd "$HOME_DIR"
mkdir -p .ssh
chmod 0700 .ssh
touch .ssh/authorized_keys
{ grep -v ' cipool-controller$' .ssh/authorized_keys || true; printf '%s %s cipool-controller\n' "$OPTS" "$PUBKEY"; } > .ssh/authorized_keys.new
mv -f .ssh/authorized_keys.new .ssh/authorized_keys
chmod 0600 .ssh/authorized_keys
AS_WORKER

if [ "$ROOTLESS" = 1 ]; then
  RUNTIME_DIR="/run/user/$WORKER_UID"
  i=0
  while [ ! -e "$RUNTIME_DIR/bus" ]; do
    i=$((i + 1))
    [ "$i" -le 30 ] || { echo "Rootless mode: $WORKER_USER's user manager is not running ($RUNTIME_DIR/bus missing). Check loginctl enable-linger $WORKER_USER." >&2; exit 1; }
    sleep 1
  done
  # Installed and started as the worker, with a clean environment, so the daemon, its data and the CLI
  # context all live under the worker's home and runtime directory.
  setpriv --reuid="$WORKER_USER" --regid="$(id -g "$WORKER_USER")" --init-groups \
    env -i HOME="$HOME_DIR" USER="$WORKER_USER" LOGNAME="$WORKER_USER" PATH="$PATH" \
    XDG_RUNTIME_DIR="$RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="unix:path=$RUNTIME_DIR/bus" /bin/sh -s <<'ROOTLESS_WORKER'
set -eu
umask 077
SOCK="$XDG_RUNTIME_DIR/docker.sock"
if [ ! -f "$HOME/.config/systemd/user/docker.service" ]; then
  dockerd-rootless-setuptool.sh install
fi
systemctl --user enable --now docker.service
i=0
while [ ! -e "$SOCK" ]; do
  i=$((i + 1))
  [ "$i" -le 30 ] || { echo "Rootless mode: the rootless Docker socket $SOCK did not appear." >&2; exit 1; }
  sleep 1
done
# The controller runs plain `docker ...` over SSH. The CLI's current context points it at this socket,
# so no DOCKER_HOST and no controller-side setting is needed.
if docker context inspect cipool-rootless >/dev/null 2>&1; then
  docker context update cipool-rootless --docker "host=unix://$SOCK" >/dev/null
else
  docker context create cipool-rootless --description "cipool rootless Docker" --docker "host=unix://$SOCK" >/dev/null
fi
docker context use cipool-rootless >/dev/null
docker info --format '{{json .SecurityOptions}}' | grep -q rootless \
  || { echo "Rootless mode: docker does not report a rootless daemon on $SOCK." >&2; exit 1; }
echo "OK: rootless Docker for $USER at unix://$SOCK (Docker CLI context cipool-rootless)."
ROOTLESS_WORKER
fi

if su -s /bin/sh "$WORKER_USER" -c 'docker info --format "{{.ServerVersion}}"' >/dev/null 2>&1; then
  echo "OK: $WORKER_USER can run docker."
elif [ "$ROOTLESS" = 1 ]; then
  echo "WARNING: $WORKER_USER cannot reach its rootless Docker yet. Check: systemctl --user status docker (as $WORKER_USER)." >&2
else
  echo "WARNING: $WORKER_USER cannot reach Docker yet. Check the daemon and the docker group." >&2
fi
if [ "$ROOTLESS" = 1 ]; then
  echo "Note: rootless mode. $WORKER_USER is not in the docker group; its containers run under its own daemon."
else
  echo "Note: the docker group is root-equivalent on this host. Use a host dedicated to CI."
fi
echo
echo "Login for the controller: $WORKER_USER"
echo "Host key fingerprints. Compare one with what the controller sees before trusting it:"
for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$k"; done
