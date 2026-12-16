#!/usr/bin/env bash
# AgentWorkspaces user-level installer. No root, no GNOME configuration changes, no reboot.
#   ./install.sh [--prefix DIR] [--bin-dir DIR] [--enable-service] [--dry-run]
# Reverse with ./uninstall.sh
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}/agent-workspaces"
BINDIR="$HOME/.local/bin"
ENABLE=0
DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2;;
    --bin-dir) BINDIR="$2"; shift 2;;
    --enable-service) ENABLE=1; shift;;
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,5p' "$0"; exit 0;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac
done
run() { if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else "$@"; fi; }

echo "== checking requirements"
missing=0
need() { command -v "$1" >/dev/null 2>&1 || { echo "  missing: $1 ($2)"; missing=1; }; }
need python3 "python3"
need systemd-run "systemd (user scopes)"
python3 -c "import gi" 2>/dev/null || { echo "  missing: python3-gi (talks to the GNOME Shell extension)"; missing=1; }
[ -e /usr/lib/x86_64-linux-gnu/libxkbcommon.so.0 ] || { echo "  missing: libxkbcommon0"; missing=1; }
if [ "$missing" = 1 ]; then echo "Install the missing items above (needs root, done by you) and re-run." >&2; exit 1; fi
echo "== installing to $PREFIX"
run mkdir -p "$PREFIX" "$BINDIR"
# replace only our own files
run rm -rf "$PREFIX/aw" "$PREFIX/bin" "$PREFIX/gnome-extension" "$PREFIX/docs" "$PREFIX/packaging"
run cp -r "$SRC/aw" "$SRC/bin" "$SRC/docs" "$SRC/gnome-extension" "$SRC/packaging" "$PREFIX/"
run find "$PREFIX" -name __pycache__ -type d -prune -exec rm -rf {} +
run chmod +x "$PREFIX/bin/agent-workspaces"
run mkdir -p "$PREFIX/.installed"
if [ "$DRY" = 0 ]; then date -Is > "$PREFIX/.installed/stamp"; fi

LINK="$BINDIR/agent-workspaces"
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
  echo "  $LINK exists and is not a symlink: leaving it alone" >&2
else
  run ln -sfn "$PREFIX/bin/agent-workspaces" "$LINK"
  [ "$DRY" = 0 ] && echo "$LINK" > "$PREFIX/.installed/link"
fi

UNITDIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
run mkdir -p "$UNITDIR"
run cp "$SRC/packaging/agent-workspaces.service" "$UNITDIR/agent-workspaces.service"
if [ "$ENABLE" = 1 ]; then
  run systemctl --user daemon-reload
  run systemctl --user enable --now agent-workspaces.service
else
  run systemctl --user daemon-reload || true
  echo "  daemon unit installed but not enabled (the CLI and agents start the daemon on demand, and it exits when idle)."
  echo "  to keep it running as a service (recommended with the GNOME extension):"
  echo "      ./install.sh --enable-service        or        systemctl --user enable --now agent-workspaces.service"
  echo "  undo: uninstall.sh, or systemctl --user disable --now agent-workspaces.service"
fi

cat <<MSG

Installed. Try:
  agent-workspaces create --name demo --agent claude-code
  agent-workspaces launch demo -- gnome-text-editor
  agent-workspaces screenshot demo -o demo.png
  agent-workspaces enter
MSG

# which agents already have a registration (read-only: `integrate <agent> status`)
CLI="$PREFIX/bin/agent-workspaces"
[ -x "$CLI" ] || CLI="$SRC/bin/agent-workspaces"
registered=""
for pair in claude-code:claude codex:codex antigravity:agy hermes:hermes; do
  command -v "${pair#*:}" >/dev/null 2>&1 || continue
  status="$(PYTHONDONTWRITEBYTECODE=1 timeout 90 "$CLI" integrate "${pair%:*}" status </dev/null 2>/dev/null || true)"
  case "$status" in *"MCP server is registered"*) registered="$registered ${pair%:*}";; esac
done

n=0
step() { n=$((n + 1)); printf '  %d. %s\n' "$n" "$1"; }
more() { printf '     %s\n' "$1"; }
printf '\nRequired next steps (this installer changed no agent configuration):\n'
for a in $registered; do
  step "agent-workspaces integrate $a install"
  [ "$a" = claude-code ] && more "upgrades the registration; without it Claude Code keeps prompting for every tool call"
done
if [ -z "$registered" ]; then
  step "agent-workspaces integrate <claude-code|codex|antigravity|hermes> install"
  more "for each agent you use"
fi
if command -v codex >/dev/null 2>&1; then
  step "agent-workspaces integrate codex install --local-provider NAME"
  more "only for local models: NAME as in [model_providers.NAME] of your Codex config"
fi
if systemctl --user is-enabled --quiet agent-workspaces.service >/dev/null 2>&1 \
   || systemctl --user is-active --quiet agent-workspaces.service >/dev/null 2>&1; then
  step "systemctl --user restart agent-workspaces.service"
else
  # started on demand, not by systemd: the old program keeps running over the replaced files
  pidfile="${AW_BASE_DIR:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/agent-workspaces}/daemon.pid"
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  if [[ "$pid" =~ ^[0-9]+$ ]] && grep -qaE 'aw\.daemon|agent-workspaces' "/proc/$pid/cmdline" 2>/dev/null; then
    step "agent-workspaces stop-daemon"
    more "workspaces keep running; the next command starts the new daemon"
  fi
fi
step "restart running agent sessions"
step "GNOME Shell extension: $PREFIX/gnome-extension/install.sh, enable it, then log out and in once"
more "this is what puts an agent's windows on its own desktop workspace; this installer changes no GNOME setting"
