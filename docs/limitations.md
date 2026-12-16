# Limitations

* X11-only apps are not supported in an agent workspace. Apps get no X11: `WAYLAND_DISPLAY` points at the workspace's relay socket.
* An app that hands its window to an already-running instance (a browser already running on the same profile, or `gnome-text-editor` already open) opens that window on your desktop, not on the agent's.
* The GNOME extension is loaded only after one log out and log in.

Live-desktop acceptance has not been run. See [STATUS.md](../STATUS.md).
