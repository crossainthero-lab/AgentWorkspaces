# Architecture

AgentWorkspaces is a desktop workspace manager. Agents run natively as the user, with the same HOME, files, apps, network, GPU, terminal and session bus. The only separation is graphical.

* **Daemon** (`aw/daemon.py`, `agent-workspaces.service`): owns the workspace records and the local JSON API (see [api.md](api.md)).
* **Workspace** (`aw/session.py`, `aw/manager.py`): one GNOME Shell workspace per agent. Apps launched into it get `WAYLAND_DISPLAY` set to the workspace's relay socket, and `DISPLAY` and `XAUTHORITY` set to the workspace's own X display (from `:200` up, with its own Xauthority cookie).
* **Relay** (`aw/wlproxy.py`, `aw/x11.py`): a per-workspace Wayland proxy (`aw.wlproxy serve --x11`). It places each app's windows on the agent's workspace and keeps agent input away from your pointer and keyboard focus. With `--x11` it also holds the workspace's X sockets and starts `xwayland-satellite` (rootless Xwayland) when the first X11 client connects. The satellite is an ordinary Wayland client of the relay, so X windows are ordinary toplevels. No extra daemon.
* **GNOME extension** (`gnome-extension/`): places agent workspaces in a row above yours, moves the relayed windows onto them, and provides the keys (see [gnome-extension.md](gnome-extension.md)).
* **CLI and MCP** (`aw/cli.py`, `aw/mcp.py`): the `agent-workspaces` command and the MCP server that agents use ([integrations.md](integrations.md)).
* **Codex shim** (`aw/codex_shim.py`, `agent-workspaces-codex-shim` units): a loopback shim for a local Codex model provider.

## X11 applications

`aw/x11.py` runs in the workspace's relay process. The chain for an X11 app is X client, Xwayland, xwayland-satellite, the relay, then GNOME Shell. xwayland-satellite is an X window manager that presents each X window as an `xdg_toplevel`, so X windows are placed and captured like Wayland windows.

* **Display allocation.** The relay claims the first free display from `:200` to `:999` using the X server's lock convention: `<tmp>/.X<n>-lock` holds the owner's pid. A lock whose owner is gone is taken over. The relay then listens on `<tmp>/.X11-unix/X<n>` and on the abstract socket of the same name. `AW_X11_TMP` overrides `<tmp>` for tests.
* **Authority.** A random 16-byte `MIT-MAGIC-COOKIE-1` is written to `Xauthority` in the workspace's runtime directory (mode 0600). The entry is for the local host name and a wildcard host.
* **Activation.** While no server runs, the relay selects on the listening sockets. On the first client it starts `xwayland-satellite :<n> -auth <Xauthority> -listenfd <fd>...` with `WAYLAND_DISPLAY` set to the workspace's relay socket and `DISPLAY` and `XAUTHORITY` removed from its environment. The satellite then accepts its clients itself, and the relay stops selecting on the sockets.
* **Satellite lookup.** `$AW_XWAYLAND_SATELLITE` (used exactly, when set), then `libexec/xwayland-satellite` next to the package, then the PATH. `Xwayland` must be on the PATH.
* **Lifecycle.** The relay reaps the satellite in its loop. A server that exits within 10 s of starting counts as a failed start. After 3 failed starts in a row, clients are refused for 30 s: each connection is accepted and closed at once, so the app fails instead of hanging. After the cool-down there is one more try. A server that ran longer and then exited is started again by the next client.
* **Status.** The relay writes `x11.json` in the runtime directory: `display`, `xauthority`, `running` and `error`. `client_env()` returns `DISPLAY` and `XAUTHORITY` only when that status and the socket both exist. `describe()` gives `state` (`on demand`, `running` or `unavailable`) and `error` for `agent-workspaces list`. `hint()` turns an app's output into one X11 sentence for `launch_app`.
* **Environment for apps.** Apps launched into a workspace get `WAYLAND_DISPLAY`, `XDG_SESSION_TYPE=wayland`, and `GDK_BACKEND`, `QT_QPA_PLATFORM` and `SDL_VIDEODRIVER` set to `wayland,x11` (or `wayland;xcb` for Qt) when X11 is usable, otherwise `wayland`. `DISPLAY` and `XAUTHORITY` come from `client_env()`.
* **Cleanup.** The relay sends the satellite SIGTERM and SIGKILL after 2 s, closes the listening sockets, and removes the socket, lock, `Xauthority` and `x11.json` files. A forked child closes the listening sockets it inherits.

### Measured cost

One NVIDIA RTX 4060 Ti machine, PSS, small samples (see [RELEASE.md](RELEASE.md)).

| State | Memory |
|---|---|
| Idle workspace, X11 not used | 10.9 MiB (10.8 MiB before the change) |
| After the first X11 app | 58.4 MiB: Xwayland 39.4, xwayland-satellite 5.0, the rest relay processes |

X11 app launch to window: 201 ms for the first (starts Xwayland), about 75 ms after that. Wayland app launch is unchanged (383 ms before, 387 ms after).
