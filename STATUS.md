# Status

Version 0.4.0.

AgentWorkspaces is corrected from a sandbox and security product into a desktop workspace manager. Agents run natively as the user; the only separation is graphical, with each agent's windows on its own GNOME Shell workspace through the extension and the per-workspace Wayland relay. The labwc backend, contained environments, guard hooks, tokens and grants, browser profile grants, private audio, the GTK viewer, bubblewrap and XWayland-per-workspace are removed.

## Verified

2026-12-11, test host, isolated headless GNOME Shell, this tree, one run each:
`run_native` 40/40 (agent apps on the agent workspace, your focus/pointer/desktop untouched while the agent types and clicks, you switch in, type, tile, take over and return, a command as you writes into your HOME with your session bus and sees /dev/dri, and the same through the MCP server: ensure_workspace, file_write, terminal_exec, launch_app, screenshot), `run_layers` 144/144 (one earlier run hit a GNOME Shell timeout in a re-enable step and passed on rerun), `run_relogin` 13/13, `run_isolated` 19/19. Unit tests pass (8 files).
Installed on the workstation (daemon 0.4.0). The live GNOME Shell still runs the previous extension until you log out and in once: until then workspaces cannot start (E_NO_SHELL).

## Known limits

* X11-only apps are not supported in an agent workspace.
* An app that hands its window to an already-running instance opens that window on the user's desktop.
* The extension is loaded only after one log out and log in.
