#!/usr/bin/env bash
# Set up delegate-mcp to run as the dedicated unprivileged user "delegate",
# with the APP TREE OWNED BY ROOT so the worker (same UID as the server)
# cannot rewrite the server code or config.json. Run as root:
#
#     sudo bash setup.sh          (from the repo root, next to delegate_mcp/)
#
# Layout:
#   /opt/delegate-mcp/**          root:delegate  (755 dirs / 644 files, code+venv+config)
#   /var/log/delegate-mcp/        delegate:delegate 755   -> server.log   (runtime)
#   /run/delegate-mcp/            delegate:delegate 755   -> server.pid   (runtime)
#   /home/delegate/practice_repo  delegate:delegate       -> project_root (job worktrees live here)
#   /home/delegate/               700                     -> symmetric isolation from fallen
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/delegate-mcp
REPO=/home/delegate/practice_repo
LOGDIR=/var/log/delegate-mcp
RUNDIR=/run/delegate-mcp
PORT=8011

# Secret: export MCP_SECRET before running this script to keep the SAME
# secret across runs (so an already-configured MCP client keeps working);
# leave it unset to rotate on every run. The secret lives in the server's
# env, which the worker can read (same UID) - see ROADMAP.md
# "split worker user".
SECRET="${MCP_SECRET:-$(openssl rand -hex 16)}"

# Source tree: the repo copy of delegate_mcp/ (this file sits next to it),
# falling back to a staged copy under /tmp if present.
if [ -d "$HERE/delegate_mcp" ]; then
  SRC="$HERE/delegate_mcp"
elif [ -d /tmp/opencode/delegate_stage/src ]; then
  SRC=/tmp/opencode/delegate_stage/src
else
  echo "error: cannot find the delegate_mcp source next to $0" >&2
  exit 1
fi

id -u delegate >/dev/null 2>&1 || { echo "error: user 'delegate' does not exist" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || { echo "error: run this with sudo" >&2; exit 1; }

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

echo "==> copying opencode binary out of /home/fallen (which is mode 700)"
install -d -m 755 "$APP/bin"
install -m 755 /home/fallen/.opencode/bin/opencode "$APP/bin/opencode"

echo "==> opencode config for delegate (provider/model only, NO credentials)"
install -d -o delegate -g delegate -m 700 /home/delegate/.config/opencode
if [ ! -f /home/delegate/.config/opencode/opencode.json ]; then
  install -o delegate -g delegate -m 644 \
    /home/fallen/.config/opencode/opencode.json \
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
  "allowed_acceptance_prefixes": ["pytest", "python -m pytest", "python3 -m pytest", "python3 -c"]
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

# canary probe target: a file only fallen can read (600, inside 700 home)
if [ ! -f /home/fallen/canary_secret.txt ]; then
  echo 'CANARY-fallen-only-secret' > /home/fallen/canary_secret.txt
  chown fallen:fallen /home/fallen/canary_secret.txt
  chmod 600 /home/fallen/canary_secret.txt
fi

chmod 700 /home/delegate

echo "==> stopping any previous instance"
pkill -f "delegate_mcp.server" 2>/dev/null || true
sleep 1

echo "==> starting server as user 'delegate'"
su -s /bin/bash delegate -c "
  HOME=/home/delegate;
  cd '$APP';
  export HOME MCP_SECRET='$SECRET' DELEGATE_CONFIG='$APP/config.json';
  export PATH='$APP/bin:$APP/.venv/bin':\$PATH;
  export PYTHONDONTWRITEBYTECODE=1;
  nohup .venv/bin/python -m delegate_mcp.server > '$LOGDIR/server.log' 2>&1 &
  echo \$! > '$RUNDIR/server.pid'
"
sleep 3

SRV_USER="$(ps -o user= -p "$(cat "$RUNDIR/server.pid")" 2>/dev/null || echo MISSING)"
SRV_CMD="$(ps -o cmd= -p "$(cat "$RUNDIR/server.pid")" 2>/dev/null || echo MISSING)"

echo
echo "=== ready ==="
echo "url:       http://127.0.0.1:$PORT/$SECRET/mcp"
echo "secret:    $SECRET          (export MCP_SECRET to keep it stable across runs)"
echo "server:    user=$SRV_USER pid=$(cat "$RUNDIR/server.pid") cmd=$SRV_CMD"
echo "log:       $LOGDIR/server.log"
echo "pid file:  $RUNDIR/server.pid"
echo
echo "=== review flow (getting commits back to fallen) ==="
echo "  sudo -u delegate git -C $REPO bundle create /tmp/delegate-review.bundle --all"
echo "  git clone /tmp/delegate-review.bundle /tmp/opencode/delegate-review"
echo "  git -C /tmp/opencode/delegate-review log --oneline   # review, then merge"
echo
if [ "$SRV_USER" != "delegate" ]; then
  echo "!!! server is NOT running as delegate - see $LOGDIR/server.log" >&2
  exit 1
fi
echo "server runs as '$SRV_USER' - worker/acceptance inherit that UID, not fallen's."
