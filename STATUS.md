# Status

Version 0.4.1.

AgentWorkspaces is corrected from a sandbox and security product into a desktop workspace manager. Agents run natively as the user; the only separation is graphical, with each agent's windows on its own GNOME Shell workspace through the extension and the per-workspace Wayland relay. The labwc backend, contained environments, guard hooks, tokens and grants, browser profile grants, private audio, the GTK viewer, bubblewrap and XWayland-per-workspace are removed.

## Verified

2026-12-11, test host, isolated headless GNOME Shell, this tree, one run each:
`run_native` 40/40 (agent apps on the agent workspace, your focus/pointer/desktop untouched while the agent types and clicks, you switch in, type, tile, take over and return, a command as you writes into your HOME with your session bus and sees /dev/dri, and the same through the MCP server: ensure_workspace, file_write, terminal_exec, launch_app, screenshot), `run_layers` 144/144 (one earlier run hit a GNOME Shell timeout in a re-enable step and passed on rerun), `run_relogin` 13/13, `run_isolated` 19/19. Unit tests pass (8 files).
Installed on the workstation (daemon 0.4.0). The live GNOME Shell still runs the previous extension until you log out and in once: until then workspaces cannot start (E_NO_SHELL).

2026-12-16, X11 apps in agent workspaces (one on-demand Xwayland per workspace, `aw/x11.py`):
Test host, isolated headless GNOME Shell, `run_x11` 44/44 (xclock, xeyes, xev, GTK3 X11-only, GTK4/X11, Qt/X11, Chrome/X11, Electron 45/X11, hardware GL, two workspaces at once, switching, recovery after the X server is killed). `run_native` 40/40 on the same tree. Unit tests pass, including `test_inherited_socket_must_be_loopback` after a test-only fix (it bound a wildcard socket it never used, which fails on hosts that have run out of ephemeral ports).
Workstation, live GNOME session, NVIDIA 595: direct GL rendering on the RTX 4060 Ti, agent click and typing in xev and Chrome/X11, a GTK4 Wayland app unchanged, no window added to the user's `:0`.
Idle workspace 10.8 -> 10.9 MiB PSS; after the first X11 app 58 MiB. Wayland launch 383 -> 387 ms median; X11 launch 201 ms cold, 75 ms warm.
The installer's cargo build branch has not been run end to end (installed here with `--xwayland-satellite`).

## Known limits

* X11 apps need `xwayland-satellite` (install.sh builds it); workspaces already running at upgrade time need one restart.
* An app that hands its window to an already-running instance opens that window on the user's desktop.
* The extension is loaded only after one log out and log in.
