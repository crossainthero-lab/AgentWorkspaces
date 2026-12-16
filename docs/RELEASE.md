# Release notes

## 0.4.1: X11 applications

X11 applications run in agent workspaces. Each workspace has its own X display, and an X11 window appears on the agent's GNOME Shell workspace like a Wayland window.

### Changes

* Each workspace gets its own X display (from `:200` up) and Xauthority cookie. The workspace's relay holds the X sockets and starts `xwayland-satellite` (rootless Xwayland) on the first X11 connection. The satellite is an ordinary Wayland client of the relay. No extra daemon, VM or container.
* Agent click coordinates are fixed for surfaces that draw their titlebar as a subsurface.
* Apps launched into a workspace no longer inherit the user's `XAUTHORITY`.
* The MCP `launch_app` result reports the exit code and output tail of an app that exits without opening a window, with an X11 hint where it applies.
* No GNOME extension code changes; only its version string moves to 0.4.1.

### Requirements

* `xwayland` and `xwayland-satellite` (tested: v0.8.3). Ubuntu 26.04 does not package `xwayland-satellite`.
* `install.sh` uses an `xwayland-satellite` already on the PATH, takes one with `--xwayland-satellite FILE`, or builds v0.8.3 with cargo into the install prefix. `AW_NO_X11_BUILD=1` skips the build. The cargo build path has not been tested end to end on a clean machine.
* Without `xwayland-satellite`, everything except X11 applications works.

### Upgrade

1. Run `./install.sh` again.
2. Restart each workspace that was already running. A workspace started before the upgrade has no X display until it is restarted.
3. Restart agent and MCP sessions to get the new launch diagnostics.

### Performance

Measured on one machine with an NVIDIA RTX 4060 Ti (driver 595). Memory is PSS. These are small samples from one machine.

| Measure | Before | After |
|---|---|---|
| Idle workspace memory | 10.8 MiB | 10.9 MiB |
| Workspace after its first X11 app | not possible | 58.4 MiB (Xwayland 39.4, xwayland-satellite 5.0, the rest relay processes) |
| Wayland app launch to window (gnome-calculator, median of 5) | 383 ms | 387 ms |
| X11 app launch to window (xclock) | did not open | 201 ms for the first launch, about 75 ms after that (median of 5) |

## 0.4.0: desktop workspace manager

AgentWorkspaces is corrected from a sandbox and security product into a desktop workspace manager. Agents run natively as you; each agent's app windows appear on that agent's GNOME Shell workspace through the extension and the per-workspace Wayland relay.

Removed: the labwc backend, contained environments, guard hooks, tokens, credentials and grants, browser profile grants, private audio, the GTK viewer, the bubblewrap sandbox and XWayland-per-workspace.

### Install

```sh
./install.sh
gnome-extension/install.sh
```

Log out and back in once, then `gnome-extensions enable agent-workspaces@agentworkspaces.dev`.

### Uninstall

```sh
gnome-extensions disable agent-workspaces@agentworkspaces.dev
gnome-extension/install.sh --uninstall
./uninstall.sh
```
