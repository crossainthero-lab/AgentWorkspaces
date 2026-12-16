#!/usr/bin/env bash
# Reverses install.sh. Leaves your GNOME settings and other extensions alone.
#   ./uninstall.sh [--prefix DIR] [--bin-dir DIR] [--stop-workspaces] [--remove-integrations]
#                  [--dry-run]
# --stop-workspaces stops them and keeps their files.
# --stop-workspaces stops every workspace (its apps end) and keeps the records.
set -euo pipefail
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}/agent-workspaces"
BINDIR="$HOME/.local/bin"
STOP=0; INTEG=0; DRY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2;;
    --bin-dir) BINDIR="$2"; shift 2;;
    --stop-workspaces) STOP=1; shift;;
    --remove-integrations) INTEG=1; shift;;
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,6p' "$0"; exit 0;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac
done
run() { if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else "$@" || true; fi; }
if [ "$DRY" = 1 ]; then export AW_NO_AUTOSTART=1; fi     # looking at what is there must not start a daemon
CLI="$PREFIX/bin/agent-workspaces"

if [ "$INTEG" = 1 ] && [ -x "$CLI" ]; then
  for a in claude-code codex antigravity hermes; do run "$CLI" integrate "$a" uninstall; done
fi
if [ "$STOP" = 1 ] && [ -x "$CLI" ]; then
  for id in $(export AW_NO_AUTOSTART=1; "$CLI" --json list 2>/dev/null | python3 -c 'import sys,json
try:
    [print(w["id"]) for w in json.load(sys.stdin)["workspaces"]]
except Exception: pass'); do run "$CLI" stop "$id"; done
fi
# python with the installed package; a failure is reported and the uninstall goes on
with_aw() { python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1])
$1" "$PREFIX" || true; }
# a Codex provider routed through the shim must not be left pointing at a program that is going away
if [ -d "$PREFIX/aw" ]; then
  if [ "$DRY" = 1 ]; then dry=True; else dry=False; fi
  with_aw "from aw import integrations
for line in integrations.remove_provider($dry):
    print(line)"
fi
UNITDIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if [ -e "$UNITDIR/agent-workspaces-codex-shim.socket" ] || [ -e "$UNITDIR/agent-workspaces-codex-shim.service" ]; then
  run systemctl --user disable --now agent-workspaces-codex-shim.socket
  run systemctl --user stop agent-workspaces-codex-shim.service
  run rm -f "$UNITDIR/agent-workspaces-codex-shim.socket" "$UNITDIR/agent-workspaces-codex-shim.service"
fi
run systemctl --user disable --now agent-workspaces.service
run rm -f "$UNITDIR/agent-workspaces.service"
run systemctl --user daemon-reload
# a daemon started on demand is no unit: it must not stay behind, running from files that are about to go
if [ -x "$CLI" ]; then run "$CLI" stop-daemon; fi
# only remove the symlink if it points at us
if [ -L "$BINDIR/agent-workspaces" ] && [ "$(readlink "$BINDIR/agent-workspaces")" = "$PREFIX/bin/agent-workspaces" ]; then
  run rm -f "$BINDIR/agent-workspaces"
fi
run rm -rf "$PREFIX"
echo "Removed. Workspaces still running (if you did not pass --stop-workspaces) keep running until you reboot or destroy them."
echo "Agent MCP registrations were $( [ "$INTEG" = 1 ] && echo removed || echo 'left in place; run: agent-workspaces integrate <agent> uninstall (before removing)')."
echo "GNOME extension (if you installed it): gnome-extensions disable agent-workspaces@agentworkspaces.dev && remove it with its own uninstall.sh."
