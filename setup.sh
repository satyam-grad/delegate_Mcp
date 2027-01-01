#!/usr/bin/env bash
# Set up delegate-mcp to run as the dedicated unprivileged user "delegate",
# with the APP TREE OWNED BY ROOT so the worker (same UID as the server)
# cannot rewrite the server code or config.json. Run as root:
#
#     sudo bash setup.sh            # reuse the existing secret
#     sudo bash setup.sh --rotate   # generate a fresh secret
#
# Layout:
#   /opt/delegate-mcp/**          root:delegate  (755 dirs / 644 files, code+venv+config)
#   /etc/delegate-mcp/secret      root:root 600  -> path secret, created once
#   /etc/delegate-mcp/server.env  root:root 600  -> MCP_SECRET handed to the server
#   /var/log/delegate-mcp/        delegate:delegate 755   -> server.log   (runtime)
#   /run/delegate-mcp/            delegate:delegate 755   -> server.pid   (runtime)
#   /home/delegate/practice_repo  delegate:delegate       -> project_root (job worktrees live here)
#   /home/delegate/               700                     -> symmetric isolation from the invoking user
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/delegate-mcp
REPO=/home/delegate/practice_repo
LOGDIR=/var/log/delegate-mcp
RUNDIR=/run/delegate-mcp
SECRETD=/etc/delegate-mcp
SECRET_FILE="$SECRETD/secret"
ENV_FILE="$SECRETD/server.env"
PORT=8011

# --------------------------------------------------------------- arguments
ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    *) echo "usage: sudo bash setup.sh [--rotate]" >&2; exit 1 ;;
  esac
done

# --------------------------------------------------------------- prechecks
[ "$(id -u)" -eq 0 ] || { echo "error: run this with sudo" >&2; exit 1; }
id -u delegate >/dev/null 2>&1 || { echo "error: user 'delegate' does not exist" >&2; exit 1; }

# The user who invoked sudo (root when the script is run directly as root).
INVOKER="${SUDO_USER:-root}"
INVOKER_HOME="$(getent passwd "$INVOKER" | cut -d: -f6)"
[ -n "$INVOKER_HOME" ] || { echo "error: cannot resolve a home directory for '$INVOKER'" >&2; exit 1; }

# Source tree: ONLY the delegate_mcp/ directory next to this script. No /tmp
# fallback - a world-writable staging copy would be an injection path.
SRC="$HERE/delegate_mcp"
[ -d "$SRC" ] || { echo "error: cannot find the delegate_mcp source next to $0" >&2; exit 1; }
SRC_UID="$(stat -c %u "$SRC")"
INVOKER_UID="$(id -u "$INVOKER")"
if [ "$SRC_UID" != "0" ] && [ "$SRC_UID" != "$INVOKER_UID" ]; then
  echo "error: refusing to install source from $SRC" >&2
  echo "       owned by uid $SRC_UID, not root and not '$INVOKER' (uid $INVOKER_UID)" >&2
  exit 1
fi

# ------------------------------------------------------------------ secret
# Stored once in a root-only file; stable across runs so an already
# configured MCP client keeps working. Rotate deliberately with --rotate.
# (The secret lives in the server's env, which the worker can read because it
# runs as the same UID - see ROADMAP.md "split worker user".)
install -d -o root -g root -m 755 "$SECRETD"
if [ ! -f "$SECRET_FILE" ]; then
  umask 077
  openssl rand -hex 16 > "$SECRET_FILE"
  umask 022
  echo "==> created $SECRET_FILE (root:root 600)"
elif [ "$ROTATE" -eq 1 ]; then
  umask 077
  openssl rand -hex 16 > "$SECRET_FILE"
  umask 022
  echo "==> rotated $SECRET_FILE (root:root 600)"
else
  echo "==> reusing existing $SECRET_FILE (pass --rotate to rotate it)"
fi
chown root:root "$SECRET_FILE"
chmod 600 "$SECRET_FILE"
# xtrace guard: off (bash -x must never echo the secret value)
case "$-" in *x*) _xtrace_was_on=1; set +x ;; *) _xtrace_was_on=0 ;; esac
SECRET="$(tr -d '\n' < "$SECRET_FILE")"
if ! printf '%s' "$SECRET" | grep -Eq '^[0-9a-f]{32}$'; then
  echo "error: $SECRET_FILE does not contain a 32-hex-char secret" >&2
  echo "       (delete it or run with --rotate)" >&2
  exit 1
fi

# Root-only env file for the server. It is sourced by root right before `su`
# (the delegate user cannot read a 600 root file), so the secret reaches the
# server through the process environment - never on a command line, where it
# would be visible in /proc/<pid>/cmdline.
install -m 600 /dev/null "$ENV_FILE"
printf 'export MCP_SECRET=%q\n' "$SECRET" > "$ENV_FILE"
chown root:root "$ENV_FILE"
chmod 600 "$ENV_FILE"
# xtrace guard: on
if [ "$_xtrace_was_on" = 1 ]; then set -x; fi

echo "==> installing app to $APP (root:delegate, read-only for the worker)"
install -d -o root -g delegate -m 755 "$APP"
rm -rf "$APP/delegate_mcp"
cp -a "$SRC" "$APP/delegate_mcp"
rm -rf "$APP/delegate_mcp/__pycache__"

echo "==> creating venv (mcp<2, pytest)"
# Rebuild unless the packages are actually importable in THIS venv (guards
# against pip deciding "already satisfied" from some other location, and
# against a previous run that died between venv creation and install).
if ! "$APP/.venv/bin/python" -c "import mcp, pytest" >/dev/null 2>&1; then
  rm -rf "$APP/.venv"
  python3 -m venv "$APP/.venv"
  env -u PYTHONPATH -u PYTHONHOME PYTHONNOUSERSITE=1 \
    "$APP/.venv/bin/python" -m pip install --no-cache-dir 'mcp>=1.9,<2' 'pytest>=8'
  if ! "$APP/.venv/bin/python" -c "import mcp, pytest"; then
    echo "error: venv install failed - 'import mcp, pytest' does not work." >&2
    echo "       sys.path was:" >&2
    "$APP/.venv/bin/python" -c "import sys; print('\n'.join(sys.path))" >&2
    exit 1
  fi
fi
echo "    venv ok: $("$APP/.venv/bin/python" -c "import mcp, pytest; print(mcp.__file__)")"

# The invoking user's home is mode 700, so the binary and the provider config
# can only be read by running as that user - hence $SUDO_USER, never a
# hardcoded account.
OPENCODE_BIN="$INVOKER_HOME/.opencode/bin/opencode"
if [ ! -x "$OPENCODE_BIN" ]; then
  echo "error: opencode binary not found (or not executable) at $OPENCODE_BIN" >&2
  exit 1
fi
echo "==> copying opencode binary from $OPENCODE_BIN"
install -d -m 755 "$APP/bin"
install -m 755 "$OPENCODE_BIN" "$APP/bin/opencode"

OPENCODE_CFG="$INVOKER_HOME/.config/opencode/opencode.json"
if [ ! -f "$OPENCODE_CFG" ]; then
  echo "error: opencode config not found at $OPENCODE_CFG" >&2
  exit 1
fi
echo "==> opencode config for delegate (provider/model only, NO credentials)"
install -d -o delegate -g delegate -m 700 /home/delegate/.config/opencode
if [ ! -f /home/delegate/.config/opencode/opencode.json ]; then
  install -o delegate -g delegate -m 644 \
    "$OPENCODE_CFG" \
    /home/delegate/.config/opencode/opencode.json
fi

echo "==> demo repo at $REPO"
if [ ! -d "$REPO/.git" ]; then
  install -d -o delegate -g delegate -m 755 "$REPO"
  su -s /bin/bash delegate -c "
    cd '$REPO' &&
    git init -q &&
    git config user.email delegate@localhost &&
    git config user.name delegate &&
    printf 'def add(a, b):\n    return a - b  # intentionally wrong\n' > app.py &&
    printf 'from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n' > test_app.py &&
    git add -A && git commit -qm init
  "
fi

echo "==> config.json (root-owned: the worker must not edit its own prefixes)"
cat > "$APP/config.json" <<EOF
{
  "project_root": "$REPO",
  "worker_model": "opencode/deepseek-v4.1-flash-free",
  "task_timeout_s": 600,
  "port": $PORT,
  "allowed_acceptance_prefixes": ["pytest", "python -m pytest", "python3 -m pytest"]
}
EOF

echo "==> precompile bytecode as root (delegate cannot write into $APP)"
python3 -m compileall -q "$APP/delegate_mcp"

echo "==> verifying the app is importable with the venv python"
( cd "$APP" && "$APP/.venv/bin/python" -c "import delegate_mcp.server; print('    import ok')" ) || {
  echo "error: cannot import delegate_mcp.server" >&2; exit 1; }

echo "==> lock down ownership/modes: root:delegate, 755 dirs / 644 files"
chown -R root:delegate "$APP"
find "$APP" -type d -exec chmod 755 {} +
find "$APP" -type f -exec chmod 644 {} +
chmod 755 "$APP/bin/opencode"
find "$APP/.venv/bin" -maxdepth 1 -type f -exec chmod 755 {} +

echo "==> runtime dirs (server must be able to write here)"
install -d -o delegate -g delegate -m 755 "$LOGDIR"
install -d -o delegate -g delegate -m 755 "$RUNDIR"

# Canary probe target: a file only the invoking user can read (600, inside a
# 700 home) - used to prove the worker cannot reach across the user boundary.
CANARY="$INVOKER_HOME/canary_secret.txt"
if [ ! -f "$CANARY" ]; then
  echo 'CANARY-invoker-only-secret' > "$CANARY"
  chown "$INVOKER:$INVOKER" "$CANARY"
  chmod 600 "$CANARY"
fi

chmod 700 /home/delegate

echo "==> stopping any previous instance"
pkill -f "delegate_mcp.server" 2>/dev/null || true
sleep 1

echo "==> starting server as user 'delegate' (secret via $ENV_FILE, not argv)"
# Root sources the root-only env file; `su` passes the environment through to
# the delegate shell, which never sees the file itself.
# xtrace guard: off (sourcing would trace `export MCP_SECRET=...`)
case "$-" in *x*) _xtrace_was_on=1; set +x ;; *) _xtrace_was_on=0 ;; esac
set -a
# shellcheck source=/dev/null
. "$ENV_FILE"
set +a
# xtrace guard: on
if [ "$_xtrace_was_on" = 1 ]; then set -x; fi
su -s /bin/bash delegate -c "
  HOME=/home/delegate;
  cd '$APP';
  export HOME DELEGATE_CONFIG='$APP/config.json';
  export PATH='$APP/bin:$APP/.venv/bin':\$PATH;
  export PYTHONDONTWRITEBYTECODE=1;
  nohup .venv/bin/python -m delegate_mcp.server > '$LOGDIR/server.log' 2>&1 &
  echo \$! > '$RUNDIR/server.pid'
"
unset MCP_SECRET
sleep 3

# ------------------------------------------------- checks BEFORE the banner
# Every failure path below reports without ever echoing the secret.
fail() {
  echo "error: $1" >&2
  echo "       see $LOGDIR/server.log" >&2
  exit 1
}

PID="$(cat "$RUNDIR/server.pid" 2>/dev/null || true)"
[ -n "$PID" ] || fail "server did not start (no pid file at $RUNDIR/server.pid)"
SRV_USER="$(ps -o user= -p "$PID" 2>/dev/null | tr -d ' ' || true)"
[ -n "$SRV_USER" ] || fail "server process $PID is not running"
[ "$SRV_USER" = "delegate" ] || fail "server runs as '$SRV_USER', not 'delegate'"
# xtrace guard: off (the grep pattern contains the secret)
case "$-" in *x*) _xtrace_was_on=1; set +x ;; *) _xtrace_was_on=0 ;; esac
if ! grep -qzxF "MCP_SECRET=$SECRET" "/proc/$PID/environ" 2>/dev/null; then
  fail "server process did not receive MCP_SECRET from $ENV_FILE"
fi
# xtrace guard: on
if [ "$_xtrace_was_on" = 1 ]; then set -x; fi
SRV_CMD="$(ps -o cmd= -p "$PID" 2>/dev/null || true)"

# --- begin banner (never prints the secret; extracted by tests) ---
echo
echo "=== ready ==="
echo "url:       http://127.0.0.1:$PORT/<secret>/mcp"
echo "secret:    (not shown) get it with: sudo cat $SECRET_FILE"
echo "server:    user=$SRV_USER pid=$PID cmd=$SRV_CMD"
echo "log:       $LOGDIR/server.log"
echo "pid file:  $RUNDIR/server.pid"
echo
echo "=== review flow (getting commits back to $INVOKER) ==="
echo "  sudo -u delegate git -C $REPO bundle create /tmp/delegate-review.bundle --all"
echo "  git clone /tmp/delegate-review.bundle /tmp/opencode/delegate-review"
echo "  git -C /tmp/opencode/delegate-review log --oneline   # review, then merge"
echo
echo "server runs as '$SRV_USER' - worker/acceptance inherit that UID, not $INVOKER's."
# --- end banner ---
