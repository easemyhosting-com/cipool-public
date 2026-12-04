#!/bin/sh
# Prepare a Mac as a cipool worker. Run on the Mac: sudo sh cipool-worker.sh
# Creates a hidden dedicated login with its own colima VM (separate from yours), installs the controller's
# key, restricted, and starts the VM at boot. Safe to re-run: the controller key line is replaced (rotation).
# Requires Homebrew colima and docker, and Remote Login turned on in System Settings > General > Sharing.
set -eu
WORKER_USER="${CIPOOL_WORKER_USER:-cipool}"
CPUS="${CIPOOL_WORKER_CPUS:-2}"
MEMORY="${CIPOOL_WORKER_MEMORY_GIB:-4}"
DISK="${CIPOOL_WORKER_DISK_GIB:-40}"
PUBKEY='__CIPOOL_PUBKEY__'
ALLOW_FROM='__CIPOOL_ALLOW_FROM__'
LABEL=com.cipool.worker.colima
PLIST="/Library/LaunchDaemons/$LABEL.plist"
LOG="/Library/Logs/cipool-worker-colima.log"

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo sh $0" >&2; exit 1; }
BREW_BIN=/opt/homebrew/bin
[ -x "$BREW_BIN/colima" ] || BREW_BIN=/usr/local/bin
[ -x "$BREW_BIN/colima" ] && [ -x "$BREW_BIN/docker" ] || { echo "Install colima and docker: brew install colima docker" >&2; exit 1; }
nc -z -G 2 127.0.0.1 22 2>/dev/null || echo "WARNING: Remote Login looks off. Turn it on in System Settings > General > Sharing." >&2
WPATH="$BREW_BIN:/usr/bin:/bin:/usr/sbin:/sbin"

if ! id "$WORKER_USER" >/dev/null 2>&1; then
  # No usable password (like the Linux script): the account is reached only with the controller key.
  NEXT_UID=$(dscl . -list /Users UniqueID | awk 'BEGIN { m = 501 } $2 >= m { m = $2 + 1 } END { print m }')
  U="/Users/$WORKER_USER"
  dscl . -create "$U"
  dscl . -create "$U" RealName "cipool worker"
  dscl . -create "$U" UserShell /bin/zsh
  dscl . -create "$U" UniqueID "$NEXT_UID"
  dscl . -create "$U" PrimaryGroupID 20
  dscl . -create "$U" NFSHomeDirectory "$U"
  dscl . -create "$U" Password '*'
  dscl . -create "$U" IsHidden 1
  createhomedir -c -u "$WORKER_USER" >/dev/null
fi
HOME_DIR=$(dscl . -read "/Users/$WORKER_USER" NFSHomeDirectory | awk '{print $2}')
# When Remote Login is limited to selected users, macOS checks this group.
if dscl . -read /Groups/com.apple.access_ssh >/dev/null 2>&1; then
  dseditgroup -o edit -a "$WORKER_USER" -t user com.apple.access_ssh
fi
OPTS="restrict"
[ -n "$ALLOW_FROM" ] && OPTS="restrict,from=\"$ALLOW_FROM\""
sudo -u "$WORKER_USER" env HOME_DIR="$HOME_DIR" OPTS="$OPTS" PUBKEY="$PUBKEY" BREW_BIN="$BREW_BIN" /bin/sh -s <<'AS_WORKER'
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
# Non-interactive SSH sessions do not load Homebrew's PATH.
printf 'export PATH="%s:$PATH"\n' "$BREW_BIN" > .zshenv.new
mv -f .zshenv.new .zshenv
AS_WORKER

# The worker's own VM, kept running by launchd across logouts and reboots.
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>UserName</key><string>$WORKER_USER</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$WPATH</string>
    <key>HOME</key><string>$HOME_DIR</string>
  </dict>
  <key>ProgramArguments</key><array>
    <string>$BREW_BIN/colima</string><string>start</string><string>--foreground</string>
    <string>--cpu</string><string>$CPUS</string><string>--memory</string><string>$MEMORY</string>
    <string>--disk</string><string>$DISK</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
EOF
chmod 0644 "$PLIST"
launchctl bootout "system/$LABEL" 2>/dev/null || true
launchctl bootstrap system "$PLIST"

echo "Starting the worker VM (the first start downloads an image)..."
i=0
until sudo -u "$WORKER_USER" -H env PATH="$WPATH" docker info --format '{{.ServerVersion}}' >/dev/null 2>&1; do
  i=$((i + 1))
  [ "$i" -le 60 ] || { echo "WARNING: Docker is not up yet. See $LOG" >&2; break; }
  sleep 5
done
[ "$i" -le 60 ] && echo "OK: $WORKER_USER can run docker in its own VM."
echo "Note: a Mac that sleeps should use the opportunistic worker class."
echo
echo "Login for the controller: $WORKER_USER"
echo "Host key fingerprints. Compare one with what the controller sees before trusting it:"
for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$k"; done
