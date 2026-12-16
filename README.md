# AgentWorkspaces

A desktop workspace manager for AI agents on Ubuntu GNOME. Agents run natively as you: same HOME, files, apps, browser profiles, network, GPU, terminal and session bus. The only separation is graphical: an agent's app windows appear on that agent's own GNOME Shell workspace, through the GNOME extension and a per-workspace Wayland relay (`aw/wlproxy.py`), instead of on your desktop. The relay also keeps agent input away from your pointer and keyboard focus. You can switch into any agent workspace, watch it, take over, and hand control back.

## Install

```sh
./install.sh                          # the service and CLI
gnome-extension/install.sh            # the GNOME Shell extension
```

Log out and back in once, so GNOME Shell loads the extension, then enable it:

```sh
gnome-extensions enable agent-workspaces@agentworkspaces.dev
```

X11 applications need `xwayland` (`sudo apt install xwayland`) and `xwayland-satellite`. `./install.sh` uses one already on the PATH, takes one with `--xwayland-satellite FILE`, or builds v0.8.3 with cargo. Without it, everything except X11 applications works.

Uninstall with `./uninstall.sh`; the extension is removed with `gnome-extension/install.sh --uninstall`. Upgrading from 0.4.0: see [docs/RELEASE.md](docs/RELEASE.md).

## Usage

```sh
agent-workspaces create --name NAME  # create and start an agent workspace
agent-workspaces launch NAME -- gnome-text-editor   # start an app on it
agent-workspaces screenshot NAME      # save a PNG of its screen
agent-workspaces enter NAME           # show its state (--takeover also pauses agent input)
agent-workspaces pause NAME           # manual takeover: agent input is rejected (E_PAUSED)
agent-workspaces resume NAME          # return control to the agent
agent-workspaces list                 # all workspaces
```

Input and window commands (`click`, `type`, `key`, `scroll`, `drag`, `window-action`, `window-move`, `window-resize`, `window-geometry`, `clipboard`) take the workspace name first; run `agent-workspaces --help` for the full list.

MCP: `agent-workspaces mcp` runs the MCP server on stdio. Register it for an agent with:

```sh
agent-workspaces integrate claude-code install     # also: codex, antigravity, hermes
agent-workspaces integrate claude-code status
agent-workspaces integrate claude-code uninstall
```

Integrations are opt-in and reversible; `--dry-run` prints what an install would change.

## Shortcuts

These come from the GNOME extension (see [gnome-extension/README.md](gnome-extension/README.md)). They use GNOME's own `switch-to-workspace` keys and add no new bindings.

| Key | Action |
|---|---|
| Ctrl+Alt+Up | go up to the first agent desktop |
| Ctrl+Alt+Down | go back to the desktop you came from |
| Ctrl+Alt+Left / Right | move along the agent row while you are in it, otherwise along your own desktops |

The agent row sits above your desktops. Super shows the overview, with one thumbnail per running agent workspace.

## Limits

* X11 apps run in an agent workspace on the agent's desktop, with no flags or wrappers. They need `xwayland` and `xwayland-satellite` (see [limitations](docs/limitations.md)). Wayland and X11 apps share one workspace. Tested applications are listed in [docs/compatibility.md](docs/compatibility.md).
* An app that hands its window to an already-running instance (a browser already running on the same profile, or `gnome-text-editor` already open) opens that window on your desktop, not on the agent's.
* The extension is loaded only after one log out and log in.

## Layout

* `aw/`: the daemon, CLI, MCP server, relay (`wlproxy.py`), integrations and Codex shim.
* `gnome-extension/`: the GNOME Shell extension that places agent workspaces in the row above yours.
* `packaging/`: systemd units for the daemon and the Codex shim.
* `docs/`: architecture, API, integrations, the extension, testing, troubleshooting, limitations and release notes.
* `tests/`: unit tests and the real integration and acceptance tests.
