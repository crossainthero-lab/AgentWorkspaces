# AgentWorkspaces GNOME Shell extension

With this extension, each native agent workspace is a real GNOME desktop in a row **above** your desktops, not one more desktop in your own row:

```text
            [ Agent 1 ] [ Agent 2 ] [ Agent 3 ]
                          ↕
      [ Desktop 1 ] [ Desktop 2 ] [ Desktop 3 ]
```

The apps an agent opens are ordinary GNOME windows on its desktop: your resolution, GNOME's decorations, tiling, dock, top bar, wallpaper and animations. The agent works there while you stay on yours. Its apps do not take your keyboard, move your pointer, switch your desktop or pop up notifications.

* **Ctrl+Alt+Up** goes up to the first agent desktop. **Ctrl+Alt+Down** comes back to the desktop you came from, with its focused window restored.
* **Ctrl+Alt+Left** and **Ctrl+Alt+Right** walk along the agent row when you are in it, and your own desktops when you are on one. Two quick presses move two.
* Up there you use an agent's apps like any app: click, type, tile, maximize, close.
* **Overview (Super):** your desktops are the row, as GNOME draws it. The agent desktops sit in a row above it, one thumbnail for each running native agent workspace. Clicking another agent thumbnail while in the agent row closes the overview and slides to it.
* **Switcher popup:** your desktops are the dots; each agent desktop is a diamond above them, lit while you are on it. The diamonds do not shrink: 12 fit on a 1024 px monitor, and beyond roughly 22 the pill runs off the screen.

This is organisation, not isolation: the apps run as you, with your files and network. See `../docs/gnome-extension.md`.

Target: GNOME Shell 50 (Ubuntu 26.04), Wayland. The service creates its default workspace `agents` on your first Ctrl+Alt+Up, and each agent gets its own desktop through its integration.

## Install

```sh
./install.sh                          # copies to ~/.local/share/gnome-shell/extensions/ and compiles the schema
gnome-extensions enable agent-workspaces@agentworkspaces.dev
```

GNOME Shell loads an extension's code once per login. A newly installed or updated extension takes effect after you log out and in.

## Roll back

```sh
gnome-extensions disable agent-workspaces@agentworkspaces.dev
./install.sh --uninstall
```

Disabling gives GNOME back its own workspace keys and its own workspace behaviour; the agent desktops become ordinary desktops in your row, with the agents' windows on them.

## What it changes while enabled

* **Nothing in GNOME's key bindings.** The extension uses GNOME's own `switch-to-workspace-*` keys (Ctrl+Alt+arrows) and does not rebind or add shortcuts. Version 0.2 removed GNOME's Ctrl+Shift+Alt+Up/Down accelerators; this version puts them back at the first enable, from its `backup` setting, and does nothing more to them.
* **Shell behaviour while you are in the agent row.** The row's own keys (Left/Right with fewer than two agent desktops) do nothing and show no popup. A `move-to-workspace-*` key is swallowed there. Keys that are not the extension's pass through to GNOME.
* **Dock.** The dock follows the agent's windows, not the hidden windows of the desktop you came from.
* **Tiling Shell (seen with 18.0).** It throws `too much recursion` from its own constructor whenever it is re-enabled, including after a lock and unlock, and what that leaves behind makes every later workspace change slower, from seconds to minutes during which the shell does not respond. Both reproduce without this extension. Disabling this extension can trigger it (GNOME re-enables the extensions loaded after it), and adding a desktop is one more workspace change for it. Logging out clears it. Only the recursion error is ignored by the test harnesses, and only after a disable.
* **A fixed number of workspaces.** If you lower it, Mutter removes agent desktops first; the extension makes them again and takes the agents' windows back up. Your own number of desktops can then differ from the setting.

## Settings

Schema `org.gnome.shell.extensions.agent-workspaces`:

* `daemon-command`: how to start the service if its systemd unit cannot;
* `test-hooks`: enables the test-only D-Bus interface (off by default);
* `backup`: state, the two GNOME accelerators recorded before the first enable of this version;
* `enter-shortcut`, `return-shortcut`, `conflicts`: obsolete, kept only so an older copy of the extension still running after an update does not crash on them. Nothing reads them.

There is no preferences window in this version (`gnome-extensions prefs` shows nothing for this extension).

## How it works

* `workspaceModel.js`: keeps each agent desktop as a Mutter workspace in a contiguous hidden suffix of the daemon's persisted order, and takes it out of every count, index, neighbour and signal the Shell sees. Your desktops stay GNOME's row, numbered 0..n-1. `setRow(ids)` takes ids; `ensureAgent`, `adopt`, `agents`, `row`, `agentIndex`, `workspaceFor`, `activeAgentId` and `entries()` are the model API. An agent desktop with only your windows left is not adopted again on re-enable.
* `agentDesktop.js`: an agent's app reaches GNOME Shell through the AgentWorkspaces relay (`aw/wlproxy.py`). The extension recognises its windows by that relay and moves each one onto its agent desktop before it is ever shown on yours, without giving it focus. It serves the service over D-Bus (`dev.agentworkspaces.ShellExtension1`: window list, screen capture, window actions, `SetRow`).
* **Agent input** never goes through Mutter, whose single seat is your pointer and keyboard. The relay delivers it to the app directly.
* `layerTransition.js`, `switcherPopup.js`, `overviewLayer.js`, `dockCompat.js`: the vertical slide, the diamonds, the thumbnails above the row, the dock.
* `extension.js`: the keys, going up and down, the service's D-Bus calls, and restoring GNOME's bindings on enable.

## Tests

Run results are in [STATUS.md](../STATUS.md); how to run the suites is in [docs/testing.md](../docs/testing.md).

All run in isolated headless GNOME Shells with private buses, `HOME` and settings; input goes through the shell's own virtual devices. Nothing reaches your session. They need `gnome-shell`, `dbus-daemon`, `glib-compile-schemas` and python3-gi with GTK 4.

| command | what it checks |
|---|---|
| `python3 -I tests/run_native.py --out DIR` | the real service, real apps through the relay, and your monitor layout and extensions; screenshots |
| `python3 -I tests/run_layers.py --out DIR` | the agent row: overview, popup, every key in every place, animation, dynamic and fixed workspaces, disable, lock, two monitors |
| `python3 -I tests/run_relogin.py --out DIR` | logging out and in with the service kept running |
| `python3 -I tests/run_isolated.py [--out DIR]` | the extension alone: its settings after a crash, the lock screen, disable, and the migration |

Before running them:

* An `AW_TEST_DIR` longer than 51 bytes is ignored with a note (unix socket paths are limited to 107 bytes); the session directory is then made in `/run/user/UID`.
* Pass `--out` as an absolute path to `run_native.py` and `run_relogin.py`: the service writes screenshots there from its own directory.
* Without Ubuntu Dock, `run_native.py` skips its two dock checks.
