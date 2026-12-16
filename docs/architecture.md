# Architecture

AgentWorkspaces is a desktop workspace manager. Agents run natively as the user, with the same HOME, files, apps, network, GPU, terminal and session bus. The only separation is graphical.

* **Daemon** (`aw/daemon.py`, `agent-workspaces.service`): owns the workspace records and the local JSON API (see [api.md](api.md)).
* **Workspace** (`aw/session.py`, `aw/manager.py`): one GNOME Shell workspace per agent. Apps launched into it get `WAYLAND_DISPLAY` set to the workspace's relay socket, and `DISPLAY` and `XAUTHORITY` set to the workspace's own X display (from `:200` up, with its own Xauthority cookie).
* **Relay** (`aw/wlproxy.py`, `aw/x11.py`): a per-workspace Wayland proxy (`aw.wlproxy serve --x11`). It places each app's windows on the agent's workspace and keeps agent input away from your pointer and keyboard focus. With `--x11` it also holds the workspace's X sockets and starts `xwayland-satellite` (rootless Xwayland) when the first X11 client connects. The satellite is an ordinary Wayland client of the relay, so X windows are ordinary toplevels. No extra daemon.
* **GNOME extension** (`gnome-extension/`): places agent workspaces in a row above yours, moves the relayed windows onto them, and provides the keys (see [gnome-extension.md](gnome-extension.md)).
* **CLI and MCP** (`aw/cli.py`, `aw/mcp.py`): the `agent-workspaces` command and the MCP server that agents use ([integrations.md](integrations.md)).
* **Codex shim** (`aw/codex_shim.py`, `agent-workspaces-codex-shim` units): a loopback shim for a local Codex model provider.
