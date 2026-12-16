# The agent workspace in GNOME: native workspaces and the Shell extension

With the GNOME Shell extension enabled, the agent workspace is a real GNOME desktop. It sits above your desktops:

```text
                 [ Agent workspace ]
                         ↕
      [ Desktop 1 ] [ Desktop 2 ] [ Desktop 3 ]
```

The apps an agent launches are ordinary GNOME windows on it, drawn by GNOME Shell at your monitor's resolution. They have
GNOME's decorations, tiling, dock, top bar, wallpaper and animations. **Ctrl+Alt+Up** goes up to it and
**Ctrl+Alt+Down** comes back to the desktop you came from. Ctrl+Alt+Left/Right walk the agent row when you are in it. These are GNOME's own workspace keys; the extension does not rebind them.
The agent works there while you stay on your desktops: it does not take your keyboard, move your pointer or switch your
desktop. Files: `gnome-extension/` (install and rollback in its `README.md`), `aw/wlproxy.py` (the relay), `aw/native.py`
(the service side).

**Status.** Live-desktop acceptance has not been run; see [STATUS.md](../STATUS.md). GNOME Shell keeps an extension's JavaScript for the life of the shell, so the new files take effect at
the next login.

## 2. Architecture

```text
 your GNOME Shell / Mutter (one seat: your pointer, your keyboard focus)
 ┌──────────────────────────────────────────────────────────────────────────────────────────────┐
 │  agent workspace   = a Mutter workspace, the last one, taken out of the row (workspaceModel.js) │
 │  your desktops     = GNOME's row, untouched                                                    │
 │  extension: puts relayed windows on the agent workspace (agentDesktop.js), draws the layer in  │
 │  the overview / popup / slide, serves dev.agentworkspaces.ShellExtension on the session bus     │
 └───────────────▲──────────────────────────────────────────────────▲────────────────────────────┘
                 │ Wayland, one connection per app connection         │ D-Bus (your session bus):
                 │                                                    │ Info, Windows, Capture, WindowAction
     relay  (aw/wlproxy.py, "aw.wlproxy serve --workspace <id>")      │
                 ▲  forwards every message; delivers the agent's      │
                 │  input to the app itself                           │
     agent's app (GTK, Chrome, Text Editor, ...)       agent-workspacesd (aw/native.py) ◀── MCP / CLI
```

An agent workspace in the daemon has a relay listener socket, which is the app's `WAYLAND_DISPLAY`.

Apps get no `DISPLAY`, so an X11-only app cannot start in a native workspace. New workspaces are native whenever the
extension answers on the session bus. Workspaces saved before this change are moved to native the next time they start
from stopped. A running one is never switched under its apps.

**The relay** (one process per app connection, so Chrome's browser and GPU processes each get one) forwards the Wayland
protocol unchanged, file descriptors included, with four exceptions:

* **Agent input.** The agent's pointer and keyboard are delivered on the app's own `wl_pointer` and `wl_keyboard`, with
  enter/leave, modifiers and the keymap GNOME gave it. The app sees a pointer and keyboard focus that exist only between
  the relay and the app. Mutter's seat, which is your pointer and your keyboard focus, is never asked. Your real input in
  the app still passes through when you are up there. If you click while the agent's pointer is inside the app, the app
  first sees the agent's pointer leave.
* **Requests made during agent input.** These carry serials the agent's input produced. When such a request would act on
  your seat, it never reaches Mutter. That covers interactive move/resize, the window menu, popup grabs, cursor changes,
  drag and drop (the app is told it was cancelled) and clipboard/primary-selection claims. A claim is dropped without
  being cancelled, so the app keeps its selection: Ctrl+A and typing over it, and copy/paste inside the app, work.
* **Activation.** `xdg_activation_v1.activate` and `gtk_surface1.present` are passed on only within 8 s of your own input
  in that app. Without your input, an app the agent drives cannot switch your desktop or show "… is ready".
* **Destroyed surfaces** are forgotten at once, so no event names a surface that no longer exists.

For each connection, the relay checks that the upstream socket is served by `gnome-shell` (peer credentials and
`/proc/<pid>/exe`). If it is not, the app is not connected.

**Placement** (`agentDesktop.js`). Mutter shows the relay's pid on each window. The relay's command line names the
workspace it serves (`--workspace <id>`), and that is how the extension recognises an agent's windows.

Mutter does not let a Wayland window draw until it has been shown once, and it never shows a window born on a workspace
you are not looking at. So a new agent window:

1. is mapped where you are, transparent, as a window type that never takes focus on map;
2. right after its first frame, moves to the agent workspace and gets its real type back;
3. becomes opaque again only after Mutter has hidden it.

A main window is then placed as Mutter places yours: centred when `center-new-windows` is on, as it is in GNOME. Dialogs
and menus of agent windows are made sticky for that first frame. While you are on your desktops, an invisible mirror
(opacity 0) keeps the agent's windows drawing. That mirror is also what a capture paints.

**The service's view** (`aw/native.py`, over `aw/shellapi.py`):

| What | How it works |
|---|---|
| `screen.info` | your primary monitor at its size and scale |
| `screen.screenshot` | `Capture`: the agent workspace's wallpaper and **this workspace's** windows, painted by GNOME Shell at native size; with `max_width` it is scaled on the GPU |
| `window.list` / `window.action` / `window.set_geometry` | `Windows` and `WindowAction`: Mutter's own move, resize, (un)maximize, (un)minimize, fullscreen, close and raise, in the agent's screen coordinates |
| input | hit-tested against the window list, topmost first, menus included; sent to the relay that owns the window under the pointer; a drag stays with the app it started in; the keyboard follows the app the agent last clicked |
| `workspace.enter` | the extension's `Enter`: you go up |

Several agents can each have a native workspace. Their windows share the one agent workspace, and each agent sees,
captures and drives only its own windows. 

## 3. Organisation, not isolation

The agent workspace keeps the agent's windows, focus and input apart from yours. It is **not** a security boundary, and
GNOME workspaces do not provide one.

| | kept apart | shared with you |
|---|---|---|
| where the windows are | agent workspace; dragging a window out in the overview moves it to your desktop, where the agent no longer drives it | the dock and the Alt+Tab app switcher list them, as they list all workspaces' windows (both are set that way on the developer's machine); picking one takes you up |
| keyboard focus | agent typing never moves your focus | when you go up and click an agent window, it gets Mutter's (your) focus as usual |
| pointer | the agent's pointer exists only between the relay and the app | none |
| clipboard | selections the app claims during agent input stay inside the app; `clipboard.get/set` is refused for native workspaces | what **you** copy in an agent app is your clipboard |
| screen capture | the agent's screenshot holds its own windows and the wallpaper only | none |
| processes, files, network, devices | nothing: apps run as you | everything a program running as you can do |
| display server | none | your GNOME Shell: a program that ignores `WAYLAND_DISPLAY` can connect to it directly, bypassing the relay |

## 4. Navigation and the layer

These are unchanged by the native rework (built 2026-11-29). Details in sections 4.1 to 4.4.

### 4.1 Keys

GNOME's handler for `switch-to-workspace-up/down` does nothing in the default horizontal layout. GNOME Shell
`windowManager.js` returns early when `layout_columns === -1` and the direction is UP or DOWN.

The extension uses GNOME's own Ctrl+Alt+Up/Down (and Left/Right in the row) and rebinds nothing. Version 0.2 had removed GNOME's Ctrl+Shift+Alt+Up/Down accelerators; the first enable of this version puts them back from the `backup` setting, and no other GNOME binding is written.

Up there, GNOME's workspace keys are swallowed: Ctrl+Alt+Left/Right, Super+Page Up/Down and the move-window keys do
nothing. This means no switch, no Desktop Cube turn and no popup. Super still opens the overview. Once the agent workspace
exists, GNOME's own Ctrl+Alt+Up goes up and Ctrl+Alt+Down comes back. With a vertical workspace layout (V-Shell) the keys
are passed through to GNOME's neighbour switch.

### 4.2 Workspace model (`workspaceModel.js`)

GNOME Shell and every extension work on one row of workspaces numbered 0..n-1. The agent workspace is a real Mutter
workspace, kept the last one. The model removes it from what the Shell's JavaScript asks:

* `n_workspaces` and `get_n_workspaces()` count your desktops only;
* `get_workspace_by_index(i)` returns your desktops;
* `Workspace.index()` is -1 for the agent workspace;
* `get_active_workspace_index()` is the desktop you came from while you are up there, which also keeps GNOME from removing
  it;
* `get_neighbor()` never leads into or out of the agent workspace;
* `append_new_workspace()`, `reorder_workspace()` and `change_workspace_by_index()` work in row positions.

`get_active_workspace()` stays truthful. Mutter's `switch-workspace` signal is corrected where the overview reads it. The
agent workspace is created when the extension is enabled and persists, as an empty desktop, when the agent closes its last
window. The top bar's and the dock's struts are mirrored onto it, so it has the same work area as a desktop.

### 4.3 Slide, popup, overview

* **Vertical slide** (`layerTransition.js`). It is built from the Shell's own `WorkspaceGroup` (real wallpaper, live window
  clones) and uses GNOME's 250 ms ease-out-cubic and 100 px spacing. It is chosen inside `animateSwitch`, so every way of
  getting there slides: the keys, the overview, Alt+Tab, notifications. Left/right keep GNOME's animation, which is Desktop
  Cube's cube when Desktop Cube is on. Desktop Cube's `_prepareWorkspaceSwitch` is never entered by a vertical move.
* **Switcher popup** (`switcherPopup.js`). GNOME draws its row of dots from the desktop count. The agent workspace is one
  diamond in a pill of its own above the row, centred, using GNOME's popup classes. The diamond is lit while you are up
  there.
* **Overview** (`overviewLayer.js`). Each row of thumbnails is your desktops as GNOME draws them: the primary monitor's,
  and with workspaces on all displays each other monitor's too. Above every row is one live GNOME `WorkspaceThumbnail`
  of the agent workspace (what it shows on that monitor), centred and the same size as the row's thumbnails. While you are
  up there, GNOME's ring is on the agent thumbnails and on none of your desktops.
  * The big view below the thumbnails scrolls only along your row, so while you are up there it shows the desktop you
    came from.
  * A click on it goes up.
  * The agent's windows can be dragged from it onto a desktop thumbnail, which moves them there.
  * Nothing of this is built while the overview is closed.

### 4.4 The dock up there

Ubuntu Dock's intellihide decides which windows to get out of the way of by comparing each window's workspace index with
`get_active_workspace_index()`. Up there, that is the desktop you came from, so the dock would dodge the hidden windows of
that desktop and ignore the agent's. `dockCompat.js` fixes this.

* **While you are up:** it imports the dock's own `intellihide.js` (the same module instance the dock uses) and checks
  only the agent workspace's windows, as if that workspace were current.
* **On your desktops:** the dock's code runs unchanged.
* **On disable:** the override is removed.

It handles Ubuntu Dock and Dash to Dock, whichever is installed, and also a dock enabled after this extension.

## 5. Your extensions

Desktop Cube, Tiling Shell, Blur my Shell, Just Perfection, User Themes and Ubuntu Dock were loaded from the developer's
installation, with the developer's settings, in every acceptance run:

* **Desktop Cube** has as many faces as you have desktops. Left/right turn it; up/down never do. The relevant hooks were
  read from its source (v35); its skybox option is off in the developer's settings and was not exercised.
* **Tiling Shell.** Super+Left on an agent window does what it does on yours. Tiling Shell keeps a layout per desktop and
  maps index -1 to the first desktop's layout, so **the agent workspace uses Desktop 1's tiling layout**. Its own bindings are not edited.
* **Blur my Shell.** The slide puts the real wallpaper behind the faces, because Blur my Shell's theme leaves
  `.workspace-animation` transparent.
* **Ubuntu Dock** is shown on the agent workspace and hides when an agent window covers it (section 4.4).
* **Just Perfection and User Themes** showed no interaction.
* **V-Shell** with a horizontal layout coexists. With a vertical layout the keys are passed to it; that combination was
  not run.

## 6. Settings

Schema `org.gnome.shell.extensions.agent-workspaces`:

* `daemon-command`: how to start the service when its systemd unit cannot.
* `enter-shortcut`, `return-shortcut`, `conflicts`: obsolete (kept so an older running copy does not crash); nothing reads them.
* `test-hooks`: the test-only D-Bus interface, off by default.

`backup`, `conflicts` and `test-hooks` are state, not options.

Going up never waits for the service. In the background the extension starts the service if needed (the systemd user unit,
else the daemon) and asks it for the default native desktop `agents` (`workspace.ensure_default`). There is never a
notification or dialog; failures go to the shell log.
