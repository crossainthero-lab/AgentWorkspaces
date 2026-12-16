#!/bin/sh
# User-level install of the AgentWorkspaces GNOME Shell extension. Needs no root.
# It copies the files and compiles the schema. It does NOT enable the extension: that is your decision
# (see README.md). Uninstall: ./install.sh --uninstall
#
#   ./install.sh [--dest DIR] [--uninstall]
#   --dest DIR   extensions directory (default: ${XDG_DATA_HOME:-~/.local/share}/gnome-shell/extensions)
set -eu
UUID="agent-workspaces@agentworkspaces.dev"
HERE=$(cd "$(dirname "$0")" && pwd)
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions"
MODE=install
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="$2"; shift 2 ;;
    --uninstall) MODE=uninstall; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
TARGET="$DEST/$UUID"
if [ "$MODE" = uninstall ]; then
  if [ -d "$TARGET" ]; then
    rm -rf "$TARGET"
    echo "removed $TARGET"
    echo "If the extension was enabled, GNOME keeps its UUID in enabled-extensions until you run:"
    echo "  gnome-extensions disable $UUID"
    echo "Log out and in (or restart the shell) to unload it completely."
  else
    echo "not installed at $TARGET"
  fi
  exit 0
fi
command -v glib-compile-schemas >/dev/null || { echo "glib-compile-schemas is required (libglib2.0-bin)" >&2; exit 1; }
mkdir -p "$TARGET/schemas"
# every module (an extension that lacks one of its modules fails to load at login), then drop the modules of an
# earlier version that this one no longer has
for f in "$HERE"/*.js "$HERE/metadata.json" "$HERE/stylesheet.css"; do cp "$f" "$TARGET/"; done
for f in "$TARGET"/*.js; do [ -e "$HERE/$(basename "$f")" ] || rm -f "$f"; done
cp "$HERE"/schemas/*.gschema.xml "$TARGET/schemas/"
missing=$(cd "$TARGET" && sed -n "s/.*from '\.\/\([A-Za-z0-9_]*\.js\)'.*/\1/p" ./*.js | sort -u | while read -r m; do [ -e "$m" ] || echo "$m"; done)
if [ -n "$missing" ]; then echo "the installed extension lacks: $missing" >&2; exit 1; fi
# glib-compile-schemas replaces the compiled file by renaming a new one over it, so a running shell that has the old
# one mapped keeps reading the old one until it restarts
glib-compile-schemas --strict "$TARGET/schemas"
echo "installed to $TARGET (not enabled)"
echo "Enable when you are ready:   gnome-extensions enable $UUID"
echo "Disable:                     gnome-extensions disable $UUID"
echo "A shell that already runs an earlier version loads this one at your next login."
