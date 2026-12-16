# Application compatibility

Verified for 0.4.1 on Ubuntu 26.04, GNOME Shell 50. "Headless" is an isolated headless GNOME Shell on an Intel HD 530; "live" is a GNOME session on an NVIDIA RTX 4060 Ti.

| Application or toolkit | Protocol | How verified |
|---|---|---|
| xclock, xeyes, xev | X11 | headless suite; xev also live (agent click and typing) |
| GTK 3, X11 only | X11 | headless suite |
| GTK 4 on X11 | X11 | headless suite |
| Qt on X11 (kdialog) | X11 | headless suite |
| Google Chrome with `--ozone-platform=x11` | X11 | headless suite; live (agent click and typing) |
| Electron 45 on X11 | X11 | headless suite |
| OpenGL (glxgears, hardware-accelerated Mesa) | X11 | headless suite; live, direct OpenGL on the GPU |
| Wayland and X11 apps in one workspace | Wayland and X11 | headless suite |
| Native Wayland applications | Wayland | headless suite (40 of 40 checks) |

The X11 suite ran 44 of 44 checks, including two workspaces at once, workspace switching with typing, and recovery after the X server was killed.

Known limitations:

* An app that hands its window to an already-running instance opens that window on your desktop.
* Other applications have not been measured.
