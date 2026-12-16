# Troubleshooting

**Workspace does not appear on the agent row.** Check that the extension is enabled (`gnome-extensions list --enabled`) and that you logged out and back in after installing it.

**An app opened on your desktop instead of the agent's.** The app handed its window to an already-running instance (see [limitations](limitations.md)). Close it there and launch it again from the agent workspace, or use a separate profile.

**`E_PAUSED`** The workspace is in manual takeover (`agent-workspaces pause`). Use `agent-workspaces resume NAME` to return control to the agent.

**An X11 app has no window.** Run `agent-workspaces --json list`: each running workspace has an `x11` object. Its `state` is `on demand`, `running` or `unavailable`, and `error` says why. X server output: `journalctl -t xwayland-satellite -n 40`. A workspace that was already running before the upgrade has no X display until it is restarted. When an app launched over MCP exits without a window, the `launch_app` result includes its output and an X11 hint where applicable.

**X11 clients are refused for 30 s.** The X server failed to start 3 times in a row, so clients are refused immediately instead of hanging. Fix the cause shown in `error` and `journalctl`. If the server dies, the next X11 client starts it again.

**Force one app to X11.** Override the toolkit in the command: `env GDK_BACKEND=x11 app`, `env QT_QPA_PLATFORM=xcb app`, or `--ozone-platform=x11` for Chromium and Electron.

**`agent-workspaces list` shows nothing.** Start the daemon with `systemctl --user start agent-workspaces`, or run `agent-workspaces daemon` in the foreground to see its errors.
