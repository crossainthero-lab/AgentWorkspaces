# Limitations

* X11 apps need `xwayland` and `xwayland-satellite` (v0.8.3). Ubuntu 26.04 does not package `xwayland-satellite`; `install.sh` builds it once into `~/.local/share/agent-workspaces/libexec/` if cargo and the build deps are present (`sudo apt install xwayland cargo clang libclang-dev libxcb1-dev libxcb-cursor-dev`). Or run `./install.sh --xwayland-satellite FILE` with an existing binary. Without it, everything except X11 apps works.
* All X11 apps of one workspace share one X server, so they can see each other, as on a normal desktop.
* X11 windows get a 25 px titlebar drawn by `xwayland-satellite`, unless the app draws its own.
* An app that hands its window to an already-running instance (a browser already running on the same profile, or `gnome-text-editor` already open) opens that window on your desktop, not on the agent's.
* The GNOME extension is loaded only after one log out and log in.

Live-desktop acceptance has not been run. See [STATUS.md](../STATUS.md).
