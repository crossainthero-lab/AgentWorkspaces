// AgentWorkspaces: optional GNOME Shell navigation.
//
// The agent row is a layer ABOVE your desktops, one desktop for each agent workspace the service runs:
//
//        [ Agent 1 ] [ Agent 2 ] [ Agent 3 ]
//                          ↕
//      [ Desktop 1 ] [ Desktop 2 ] [ Desktop 3 ]
//
// Ctrl+Alt+Up goes up to the first agent desktop, Ctrl+Alt+Down comes back to the desktop you came from, and
// Ctrl+Alt+Left/Right walk the row you are in. These are GNOME's own workspace keys: nothing is rebound.
//
// An agent desktop is a real Mutter workspace, and the apps an agent runs are ordinary GNOME windows on it (native
// resolution, decorations, tiling, dock, Alt+Tab): agentDesktop.js puts them there without them ever taking your keyboard
// or showing on your desktop, keeps them drawing while you are elsewhere, and lets the AgentWorkspaces service see them.
// Input from the agent never goes through Mutter (one seat: it would be YOUR pointer); the AgentWorkspaces relay delivers
// it to the app directly (aw/wlproxy.py).
// So that an agent desktop never shows up as one of your desktops, workspaceModel.js takes the row out of every count,
// index, neighbour and signal the Shell's JavaScript sees; the overview (overviewLayer.js), the switcher popup
// (switcherPopup.js) and the slides (layerTransition.js) then draw the layer where it belongs, and everything GNOME does
// for your desktops (dynamic workspaces, the left/right animation, Desktop Cube, the dock) keeps working on a row that
// never contained it.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import {Extension, InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {WorkspaceAnimationController} from 'resource:///org/gnome/shell/ui/workspaceAnimation.js';
import {WorkspaceSwitcherPopup} from 'resource:///org/gnome/shell/ui/workspaceSwitcherPopup.js';

import {WorkspaceModel} from './workspaceModel.js';
import {LayerTransition} from './layerTransition.js';
import {SwitcherIndicator} from './switcherPopup.js';
import {OverviewLayer} from './overviewLayer.js';
import {AgentDesktop, rememberAgentDesktops, rememberedPlace} from './agentDesktop.js';
import {DockCompat} from './dockCompat.js';

const GNOME_WM = 'org.gnome.desktop.wm.keybindings';
// Earlier versions removed accelerators from these GNOME keys while enabled, recording them in `backup`: put back on enable.
const TAKEOVER_KEYS = ['switch-to-workspace-up', 'switch-to-workspace-down', 'move-to-workspace-up', 'move-to-workspace-down'];
// GNOME's workspace keybindings, each with the modes GNOME itself registers it for (windowManager.js). Ours replace the
// handlers with the same modes, and disable() puts GNOME's handler back with them.
const WORKSPACE_KEYS = [];
for (const action of ['switch', 'move']) {
    for (const target of ['left', 'right', 'up', 'down', 'last', ...Array.from({length: 12}, (_, i) => `${i + 1}`)]) {
        const modes = action === 'move' && Number(target)
            ? Shell.ActionMode.NORMAL : Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW;
        WORKSPACE_KEYS.push([`${action}-to-workspace-${target}`, modes]);
    }
}
// Public interface on the session bus. Enter/Return do what Ctrl+Alt+Up/Down do (and nothing on the lock screen). The rest
// is for the AgentWorkspaces service: which agent desktops there are (SetRow), which windows an agent has, a capture of
// its screen, and window actions on its windows (never on yours).
const PUBLIC_NAME = 'dev.agentworkspaces.ShellExtension';
const PUBLIC_PATH = '/dev/agentworkspaces/ShellExtension';
const PUBLIC_IFACE = `
<node>
  <interface name="dev.agentworkspaces.ShellExtension1">
    <method name="Enter"/>
    <method name="Return"/>
    <method name="SetRow">
      <arg type="s" name="rows" direction="in"/>
      <arg type="s" direction="out"/>
    </method>
    <method name="Info">
      <arg type="s" direction="out"/>
    </method>
    <method name="Windows">
      <arg type="s" name="workspace" direction="in"/>
      <arg type="s" direction="out"/>
    </method>
    <method name="Capture">
      <arg type="s" name="workspace" direction="in"/>
      <arg type="s" name="path" direction="in"/><arg type="s" name="options" direction="in"/>
      <arg type="s" direction="out"/>
    </method>
    <method name="WindowAction">
      <arg type="s" name="workspace" direction="in"/>
      <arg type="u" name="window" direction="in"/><arg type="s" name="action" direction="in"/>
      <arg type="s" name="args" direction="in"/><arg type="s" direction="out"/>
    </method>
  </interface>
</node>`;
const API_ERROR = 'dev.agentworkspaces.ShellExtension.Error';
const TEST_IFACE = `
<node>
  <interface name="dev.agentworkspaces.ShellExtension.Test">
    <method name="State"><arg type="s" direction="out"/></method>
    <method name="Enter"/>
    <method name="Return"/>
    <method name="Screenshot"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="HideOverview"/>
    <method name="ClearNotifications"/>
  </interface>
</node>`;

// ---- accelerator helpers ---------------------------------------------------------------------

function normalizeAccel(accel) {
    // '<Control><Shift><Alt>Down' -> 'alt+ctrl+shift+down'. Enough to compare accelerators from GSettings.
    const mods = new Set();
    let rest = accel.trim();
    for (;;) {
        const m = rest.match(/^<([^>]+)>/);
        if (!m)
            break;
        const name = m[1].toLowerCase();
        const map = {control: 'ctrl', primary: 'ctrl', ctrl: 'ctrl', alt: 'alt', mod1: 'alt', shift: 'shift',
            super: 'super', mod4: 'super', meta: 'super', hyper: 'super'};
        mods.add(map[name] ?? name);
        rest = rest.slice(m[0].length);
    }
    return [...[...mods].sort(), rest.toLowerCase()].join('+');
}

function sameAccel(a, b) {
    return normalizeAccel(a) === normalizeAccel(b);
}

function log(msg) {
    console.log(`[agent-workspaces] ${msg}`);
}

// ---- the extension --------------------------------------------------------------------------

// The service's side of the public D-Bus interface. Every window it names must be a window of that agent workspace
// (agentDesktop.js): nothing here can see or touch your windows.
class ServiceApi {
    constructor(ext) {
        this._ext = ext;
    }

    Enter() {
        this._ext._onEnter();
    }

    Return() {
        this._ext._onReturn();
    }

    SetRowAsync([rows], invocation) {
        this._call(invocation, () => this._ext.setRow(rows));
    }

    _call(invocation, fn) {
        if (!this._ext.desktop) {
            invocation.return_dbus_error(`${API_ERROR}.Unavailable`, 'the agent layer is not running');
            return;
        }
        Promise.resolve().then(fn).then(result => {
            invocation.return_value(new GLib.Variant('(s)', [JSON.stringify(result ?? null)]));
        }).catch(e => {
            invocation.return_dbus_error(`${API_ERROR}.Failed`, String(e?.message ?? e));
        });
    }

    InfoAsync([], invocation) {
        this._call(invocation, () => this._ext.desktop.info());
    }

    WindowsAsync([workspace], invocation) {
        this._call(invocation, () => this._ext.desktop.describe(workspace));
    }

    CaptureAsync([workspace, path, options], invocation) {
        this._call(invocation, () => this._ext.desktop.capture(workspace, path, JSON.parse(options || '{}')));
    }

    WindowActionAsync([workspace, window, action, args], invocation) {
        this._call(invocation, () =>
            this._ext.desktop.windowAction(workspace, window, action, JSON.parse(args || '{}')));
    }
}

export default class AgentWorkspacesExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._wmSettings = new Gio.Settings({schema_id: GNOME_WM});
        this._queued = null;
        this._queuedTimer = 0;
        this._rowSeq = 0;             // counts SetRow calls: an older workspace.list answer must not undo one
        this._startRows = null;       // a row that arrived while the shell was still starting

        // An earlier version of this extension removed GNOME accelerators while enabled: give them back.
        this._restoreBindings('left by an earlier version of this extension');

        this._handlers = [this._settings.connect('changed::test-hooks', () => this._syncTestHooks())];
        this._syncTestHooks();
        this._exportPublic(true);

        // The workspace model first: from here on the Shell sees only your desktops, whatever the agent layer does.
        this.model = new WorkspaceModel({
            busy: () => !!this._transition?.running,
            canSwitch: () => this._canNavigate(),
        });
        this.model.install();
        this.desktop = new AgentDesktop(this);
        // After a lock/unlock or an update the extension is enabled again: the agent desktops of before are the agent
        // desktops again, not desktops at the end of your row.
        this.model.adopt(this.desktop.orphanedDesktops());
        this.model.recall(rememberedPlace());
        this.desktop.enable();
        this._dock = new DockCompat(this.model);
        this._dock.enable();
        this._modelIds = [this.model.connect('layer-changed', (_m, inAgent) => this._onLayerChanged(inAgent))];
        this._transition = new LayerTransition(this.model);
        this._patchAnimation();
        this._guardSwipe();
        // Mutter's own switch-workspace signal carries native indices; see _onSwitchWorkspace.
        this._switchId = global.window_manager.connect('switch-workspace', (_wm, _from, to) => this._onSwitchWorkspace(to));
        this._switcher = new SwitcherIndicator(this.model);
        this._switcher.enable();
        this._patchKeyHandlers();
        // There is always an agent desktop above yours (created once the shell has started).
        if (Main.layoutManager._startingUp)
            Main.layoutManager.connectObject('startup-complete', () => this._startRow(), this);
        else
            this._startRow();
        // The overview layer is built only when the overview first opens: nothing exists at login. Enabled again while
        // it is open (another extension was turned off), it is built at once.
        this._overviewId = Main.overview.connect('showing', () => this._addOverviewLayer());
        if (Main.overview.visible) {
            this._addOverviewLayer();
            if (this.model.agentActive)
                this._keepOverviewRow();
        }
        // Locking the screen ends whatever is animating or queued: nothing may fire behind the lock screen.
        this._sessionId = Main.sessionMode.connect('updated', () => {
            if (Main.sessionMode.isLocked) {
                this._queued = null;
                this._transition?.cancel();
            } else {
                this.model?.sweep();
            }
        });
    }

    disable() {
        this._queued = null;
        if (this._queuedTimer) {
            GLib.source_remove(this._queuedTimer);
            this._queuedTimer = 0;
        }
        if (this._sessionId) {
            Main.sessionMode.disconnect(this._sessionId);
            this._sessionId = 0;
        }
        if (this._overviewId) {
            Main.overview.disconnect(this._overviewId);
            this._overviewId = 0;
        }
        Main.layoutManager.disconnectObject(this);
        this._layer?.destroy();
        this._layer = null;
        this._unpatchKeyHandlers();
        if (this._switchId) {
            global.window_manager.disconnect(this._switchId);
            this._switchId = 0;
        }
        this._switcher?.disable();
        this._switcher = null;
        this._transition?.cancel();
        this._releaseSwipe();
        this._injections?.clear();
        this._injections = null;
        this._transition = null;
        for (const id of this._modelIds ?? [])
            this.model.disconnect(id);
        this._modelIds = null;
        this._dock?.disable();
        this._dock = null;
        this.desktop?.disable();
        this.desktop = null;
        // enabled again in this shell: the same workspaces are the agents', and Down leads where it led
        rememberAgentDesktops(this.model?.entries(), this.model?.memory());
        this.model?.uninstall();
        this.model = null;
        this._exportPublic(false);
        for (const id of this._handlers ?? [])
            this._settings.disconnect(id);
        this._handlers = null;
        this._exportTestHooks(false);
        this._startRows = null;
        this._settings = null;
        this._wmSettings = null;
    }

    _addOverviewLayer() {
        if (!this._layer && this._settings && !Main.layoutManager._startingUp)
            this._layer = new OverviewLayer(this);
    }

    // ---- the agent row ----------------------------------------------------------------------------

    _startRow() {
        if (!this.model)
            return;
        if (this._startRows)
            this.model.setRow(this._startRows);
        else
            this.model.ensureAgent();
        this._startRows = null;
        this._refreshRow().catch(e => log(`service: ${e.message}`));
    }

    _applyRow(ids) {
        if (Main.layoutManager._startingUp)
            this._startRows = ids;
        else
            this.model.setRow(ids);
    }

    /** D-Bus SetRow: the ordered agent workspaces ([{id, name}]) the service runs on this shell. */
    setRow(json) {
        const rows = JSON.parse(json);
        if (!Array.isArray(rows) || !rows.every(r => typeof r?.id === 'string' && r.id))
            throw new Error('rows must be a list of {"id", "name"}');
        this._rowSeq++;
        this._applyRow(rows.map(r => r.id));
        return {row: this.model.row, active: this.model.activeAgentId};
    }

    /**
     * Ask the service which agent desktops there are. A running service is only asked; with `start` it is started when it
     * is not running, and asked to have the default agent desktop ready when it runs none.
     */
    async _refreshRow({start = false} = {}) {
        const model = this.model;
        if (!this._daemonAlive() && !(start && await this._startDaemon()))
            return;
        const seq = this._rowSeq;
        const list = async () => {
            const {workspaces} = await this._daemonCall('workspace.list', {});
            return (workspaces ?? []).filter(w => w.state === 'running' && w.backend === 'native').map(w => w.id);
        };
        let ids = await list();
        if (!ids.length && start) {
            const r = await this._daemonCall('workspace.ensure_default', {}, 15000);
            log(`default agent desktop ${r?.created ? 'created' : 'ready'}: ${r?.name}`);
            ids = await list();
        }
        // disabled meanwhile, or the service has pushed a newer row
        if (this.model === model && seq === this._rowSeq)
            this._applyRow(ids);
    }

    // ---- GNOME accelerators an earlier version removed -------------------------------------------

    /** Put back what an earlier version removed. Merges into the current value, so a binding the user changed in the
     *  meantime is not overwritten. Idempotent. */
    _restoreBindings(why) {
        let raw = this._settings.get_string('backup');
        if (!raw)
            return;
        try {
            const backup = JSON.parse(raw);
            for (const [key, v] of Object.entries(backup)) {
                if (!TAKEOVER_KEYS.includes(key))
                    continue;
                const cur = this._wmSettings.get_strv(key);
                const merged = [...cur];
                for (const acc of v.removed) {
                    if (!merged.some(c => sameAccel(c, acc)))
                        merged.push(acc);
                }
                // keep the original order when possible
                const ordered = v.before.filter(a => merged.includes(a)).concat(merged.filter(a => !v.before.includes(a)));
                this._wmSettings.set_strv(key, ordered);
            }
            log(`restored GNOME keybindings (${why})`);
        } catch (e) {
            log(`could not restore keybindings: ${e}`);
            return; // keep the backup so it can be retried or restored by hand
        }
        this._settings.set_string('backup', '');
        Gio.Settings.sync();
    }

    // ---- navigation -------------------------------------------------------------------------------
    //
    // Nothing here decides how a switch LOOKS: every switch, whoever starts it (these keys, the overview, Alt+Tab, the
    // dock icon of an agent app, Mutter itself), passes through animateSwitch, and the one patched there (_patchAnimation)
    // plays our slide for a switch that involves an agent desktop and GNOME's own (or Desktop Cube's) for every other one.
    // What this code decides is where you go, and what has to be there when you arrive.

    _wm() {
        return global.workspace_manager;
    }

    _isVertical() {
        return this._wm().layout_rows === -1;
    }

    // The one place the animation of a switch is chosen. A switch that involves an agent desktop is ours (vertical into and
    // out of the row, horizontal inside it); between your desktops it is GNOME's, with the Shell's own indices (Mutter's
    // signal numbers workspaces natively). GNOME's animation is never given an agent desktop.
    _patchAnimation() {
        const ext = this;
        const proto = WorkspaceAnimationController.prototype;
        this._injections = new InjectionManager();
        this._injections.overrideMethod(proto, 'animateSwitch', original => function (from, to, direction, onComplete) {
            const model = ext.model;
            if (!model || !ext._transition)
                return original.call(this, from, to, direction, onComplete);
            const fromWs = model.nativeAt(from);
            const toWs = model.nativeAt(to);
            if (model.isAgent(fromWs) || model.isAgent(toWs)) {
                ext._transition.play(fromWs, toWs, onComplete);
                return undefined;
            }
            return original.call(this, model.toPersonalIndex(from), model.toPersonalIndex(to), direction, onComplete);
        });
        this._injections.overrideMethod(proto, 'cancelSwitchAnimation', original => function () {
            ext._transition?.cancel();
            return original.call(this);
        });
    }

    // GNOME's swipe between desktops (touchpad, desktop drag) lays out your desktops only and throws when it starts on an
    // agent desktop, so it is off while you are in the agent row. GNOME itself turns it back on after a switch and when the
    // overview closes: turned off again then.
    _guardSwipe() {
        this._swipe = Main.wm._workspaceAnimation?._swipeTracker ?? null;
        if (!this._swipe)
            return;
        this._swipeId = this._swipe.connect('notify::enabled', () => this._syncSwipe());
        this._syncSwipe();
    }

    _syncSwipe() {
        if (this._swipe?.enabled && this.model?.agentActive)
            this._swipe.enabled = false;
    }

    _releaseSwipe() {
        if (!this._swipe)
            return;
        this._swipe.disconnect(this._swipeId);
        this._swipe.enabled = true;
        this._swipe = null;
    }

    // GNOME's workspace keys. On your desktops they are GNOME's own, untouched, with one addition in the horizontal
    // layout, where Up means nothing to GNOME: it goes up to the first agent desktop. In the agent row Left/Right walk
    // the row, Down comes back, and every other workspace key does nothing: no switch, no window moved, no cube turn.
    // With a vertical workspace layout everything is passed through. The binding's name decides, so Super+Page Up/Down,
    // Super+Alt+arrows and whatever else you bound follow the same rule as Ctrl+Alt+arrows.
    _patchKeyHandlers() {
        this._origSwitcher = Main.wm._showWorkspaceSwitcher.bind(Main.wm);
        for (const [name, modes] of WORKSPACE_KEYS) {
            Main.wm.setCustomKeybindingHandler(name, modes, (display, window, event, binding) =>
                this._onWorkspaceKey(display, window, event, binding));
        }
        this._keysPatched = true;
    }

    _unpatchKeyHandlers() {
        if (!this._keysPatched)
            return;
        for (const [name, modes] of WORKSPACE_KEYS)
            Main.wm.setCustomKeybindingHandler(name, modes, Main.wm._showWorkspaceSwitcher.bind(Main.wm));
        this._keysPatched = false;
    }

    _onWorkspaceKey(display, window, event, binding) {
        const name = binding.get_name();
        const model = this.model;
        const wm = this._wm();
        const inRow = !!model?.agentActive;
        const index = inRow ? model.agentIndex(wm.get_active_workspace()) : wm.get_active_workspace_index();
        const count = inRow ? model.agents.length : wm.n_workspaces;
        log(`key ${name} row=${inRow ? 'agent' : 'desktop'} index=${index}/${count}`);
        // The newest key wins: a way up or down still waiting for a slide to end must not undo what you press now.
        this._queued = null;
        if (!model || this._isVertical()) {
            this._origSwitcher(display, window, event, binding);
            return;
        }
        if (!inRow) {
            if (name === 'switch-to-workspace-up' && model.hasAgent)
                this._onEnter();
            else
                this._origSwitcher(display, window, event, binding);
            return;
        }
        if (name === 'switch-to-workspace-down')
            this._onReturn();
        else if (name === 'switch-to-workspace-left')
            this._step(Meta.MotionDirection.LEFT);
        else if (name === 'switch-to-workspace-right')
            this._step(Meta.MotionDirection.RIGHT);
    }

    // Previous/next agent desktop, clamped. Mutter switches at once (the slide only shows it), so two quick presses
    // move two desktops.
    _step(direction) {
        if (!this._canNavigate() || this.model.agents.length < 2)
            return;
        const active = this._wm().get_active_workspace();
        const next = active.get_neighbor(direction);
        if (next !== active)
            next.activate(global.get_current_time());
        this._showSwitcher(-1);
    }

    _canNavigate() {
        return Main.sessionMode.hasWorkspaces && !Main.sessionMode.isLocked;
    }

    // The overview scrolls its row of desktops to the index in Mutter's switch-workspace signal (WorkspacesDisplay), and that
    // index is a native one: for an agent desktop it points past the end of the row. The row stays where it is while you
    // are up in the agent row (its current desktop is the one you came from), so put it back; the shared adjustment
    // is bound both ways, so this reaches every view that follows it.
    _onSwitchWorkspace(to) {
        const m = this.model;
        if (m?.isAgent(m.nativeAt(to)))
            this._keepOverviewRow();
    }

    _keepOverviewRow() {
        const adjustment = Main.overview._overview?.controls?._workspaceAdjustment;
        if (!adjustment)
            return;
        adjustment.remove_transition('value');
        adjustment.value = this._wm().get_active_workspace_index();
    }

    // What has to be true on arrival, by whichever way you got there. Up there GNOME itself gives the keyboard to the
    // agent window on top (or to nothing, on an empty agent desktop); coming back, it goes to the window you were in.
    _onLayerChanged(inAgent) {
        log(inAgent ? 'up in the agent layer' : 'back on your desktops');
        if (inAgent) {
            this._syncSwipe();
        } else {
            if (this._swipe && !this._transition?.running)
                this._swipe.enabled = true;
            this._restoreFocusSoon();
        }
    }

    // Coming back: the keyboard returns to the window you were in.
    _restoreFocusSoon() {
        if (Main.overview.visible)
            return;
        const focus = this.model?.originFocus;
        if (!focus)
            return;
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 0, () => {
            if (this.model && !this.model.agentActive && global.display.focus_window !== focus) {
                try {
                    focus.activate(global.get_current_time());
                } catch (e) { /* window went away */ }
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    // The little pill of dots GNOME shows when you switch with the keyboard, for a move into or out of the agent layer too
    // (-1: the agent layer is where you are). The same popup GNOME's own handler makes, so it is also the one
    // that keeps dynamic workspaces from being tidied while it is up.
    _showSwitcher(activeIndex) {
        if (Main.overview.visible || !Main.sessionMode.hasWorkspaces)
            return;
        try {
            const wm = Main.wm;
            if (wm._workspaceSwitcherPopup == null) {
                wm._workspaceTracker.blockUpdates();
                wm._workspaceSwitcherPopup = new WorkspaceSwitcherPopup();
                wm._workspaceSwitcherPopup.connect('destroy', () => {
                    wm._workspaceTracker.unblockUpdates();
                    wm._workspaceSwitcherPopup = null;
                    wm._isWorkspacePrepended = false;
                });
            }
            wm._workspaceSwitcherPopup.display(activeIndex);
        } catch (e) {
            log(`switcher popup: ${e}`);
        }
    }

    // A click on an agent thumbnail in the overview: close the overview, then go to that desktop.
    enterFromOverview(workspace) {
        this._afterOverview(() => this.enter(workspace));
    }

    // From the Activities overview (Super): close it first, then travel. The slide needs the normal workspace view,
    // and leaving the shell in the overview of another workspace would be a surprise.
    _afterOverview(fn) {
        if (this._transition?.running) {
            // A slide is still running (the key was pressed again half way): let it finish, then do this; only the
            // last request counts. Cancelling would make it jump to its end position.
            this._queued = fn;
            this._runQueuedSoon();
            return;
        }
        if (!Main.overview.visible && !Main.overview.animationInProgress) {
            fn();
            return;
        }
        let done = false;
        let hid = 0;
        let timer = 0;
        const run = () => {
            if (done)
                return;
            done = true;
            if (hid)
                Main.overview.disconnect(hid);
            if (timer)
                GLib.source_remove(timer);
            fn();
        };
        hid = Main.overview.connect('hidden', run);
        timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 900, () => {
            timer = 0;
            run();
            return GLib.SOURCE_REMOVE;
        });
        Main.overview.hide();
    }

    _runQueuedSoon() {
        if (this._queuedTimer)
            return;
        this._queuedTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 40, () => {
            if (this._transition?.running)
                return GLib.SOURCE_CONTINUE;
            this._queuedTimer = 0;
            const q = this._queued;
            this._queued = null;
            if (q)
                q();
            return GLib.SOURCE_REMOVE;
        });
    }

    _onEnter() {
        if (!this._canNavigate())
            return;
        try {
            this._afterOverview(() => this.enter());
        } catch (e) {
            log(`enter failed: ${e}\n${e.stack}`);
        }
    }

    _onReturn() {
        if (!this._canNavigate())
            return;
        try {
            this._afterOverview(() => this.leave());
        } catch (e) {
            log(`return failed: ${e}\n${e.stack}`);
        }
    }

    // Up to the first agent desktop (a real workspace, so this is a workspace switch with the vertical slide), or to the
    // one you clicked in the overview (from another agent desktop: the horizontal slide). On the way up the
    // AgentWorkspaces service is asked, in the background, which agent desktops there are and to have the default one
    // ready; going up never waits for it.
    enter(workspace = null) {
        const model = this.model;
        const up = !model.agentActive;
        if (this._transition?.running || (!workspace && !up))
            return;
        if (workspace && !model.isAgent(workspace))
            return;                                 // removed while the overview was closing
        (workspace ?? model.ensureAgent()).activate(global.get_current_time());
        this._showSwitcher(-1);
        if (up)
            this._refreshRow({start: true}).catch(e => log(`service: ${e.message}`));
    }

    leave() {
        const model = this.model;
        if (!model.agentActive)
            return;
        // The desktop you came from; if GNOME has removed it meanwhile, the one at the same place in the row.
        let target = model.origin ?? model.fallbackPersonal();
        if (!target)
            target = this._wm().append_new_workspace(false, global.get_current_time());
        if (target && !model.isAgent(target)) {
            target.activate(global.get_current_time());   // your desktop comes back up from below
            this._showSwitcher(model.personalIndex(target));
        }
    }

    // ---- the AgentWorkspaces service ------------------------------------------------------------------

    // Same locations as the Python side (aw/paths.py).
    _baseDir() {
        return GLib.getenv('AW_BASE_DIR') ||
            GLib.build_filenamev([GLib.get_user_runtime_dir(), 'agent-workspaces']);
    }

    _socketPath() {
        return GLib.build_filenamev([this._baseDir(), 'api.sock']);
    }

    _daemonCall(method, params, timeoutMs = 4000) {
        return new Promise((resolve, reject) => {
            const client = new Gio.SocketClient();
            const cancel = new Gio.Cancellable();
            const timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
                cancel.cancel();
                return GLib.SOURCE_REMOVE;
            });
            const done = (fn, v) => {
                GLib.source_remove(timer);
                try {
                    client.close?.();
                } catch (e) { /* ignore */ }
                fn(v);
            };
            const addr = Gio.UnixSocketAddress.new(this._socketPath());
            client.connect_async(addr, cancel, (c, res) => {
                let conn;
                try {
                    conn = client.connect_finish(res);
                } catch (e) {
                    GLib.source_remove(timer);
                    reject(new Error('daemon-unavailable'));
                    return;
                }
                const req = JSON.stringify({v: 2, id: 1, method, params}) + '\n';
                const out = conn.get_output_stream();
                const input = new Gio.DataInputStream({base_stream: conn.get_input_stream()});
                out.write_all_async(new TextEncoder().encode(req), GLib.PRIORITY_DEFAULT, cancel, (o, r2) => {
                    try {
                        o.write_all_finish(r2);
                    } catch (e) {
                        done(reject, e);
                        return;
                    }
                    input.read_line_async(GLib.PRIORITY_DEFAULT, cancel, (i, r3) => {
                        try {
                            const [line] = i.read_line_finish_utf8(r3);
                            const msg = JSON.parse(line);
                            if (msg.ok)
                                done(resolve, msg.result);
                            else
                                done(reject, new Error(`${msg.error?.code}: ${msg.error?.message}`));
                        } catch (e) {
                            done(reject, e);
                        } finally {
                            conn.close(null);
                        }
                    });
                });
            });
        });
    }

    // ---- the service: never a silent no-op, never an invisible desktop ---------------------------------

    _daemonAlive() {
        // A unix-socket connect to a local file answers at once, so this is fine to do synchronously on a key press.
        try {
            const c = new Gio.SocketClient();
            const conn = c.connect(Gio.UnixSocketAddress.new(this._socketPath()), null);
            conn.close(null);
            return true;
        } catch (e) {
            return false;
        }
    }

    _daemonCommand() {
        const custom = this._settings.get_string('daemon-command');
        if (custom)
            return custom;
        const home = GLib.get_home_dir();
        for (const c of [GLib.build_filenamev([home, '.local', 'share', 'agent-workspaces', 'bin', 'agent-workspaces']),
            GLib.build_filenamev([home, '.local', 'bin', 'agent-workspaces']),
            GLib.find_program_in_path('agent-workspaces')]) {
            if (c && GLib.file_test(c, GLib.FileTest.IS_EXECUTABLE))
                return c;
        }
        return null;
    }

    _run(argv, timeoutMs) {
        // Run a command, resolve with its exit status (-1: could not run, -2: timed out). Never blocks the shell.
        return new Promise(resolve => {
            let proc;
            try {
                proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
            } catch (e) {
                resolve(-1);
                return;
            }
            const timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
                try {
                    proc.force_exit();
                } catch (e) { /* gone */ }
                resolve(-2);
                return GLib.SOURCE_REMOVE;
            });
            proc.wait_async(null, (p, res) => {
                GLib.source_remove(timer);
                try {
                    p.wait_finish(res);
                    resolve(p.get_exit_status());
                } catch (e) {
                    resolve(-1);
                }
            });
        });
    }

    _waitForSocket(ms) {
        return new Promise(resolve => {
            const t0 = GLib.get_monotonic_time();
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
                if (this._daemonAlive()) {
                    resolve(true);
                    return GLib.SOURCE_REMOVE;
                }
                if ((GLib.get_monotonic_time() - t0) / 1000 > ms) {
                    resolve(false);
                    return GLib.SOURCE_REMOVE;
                }
                return GLib.SOURCE_CONTINUE;
            });
        });
    }

    /** Start the AgentWorkspaces service: the systemd user unit first, else the daemon itself, with bounded waits.
     *  Resolves true when the socket answers; otherwise says exactly why in a notification and resolves false. */
    async _startDaemon() {
        if (this._daemonAlive())
            return true;
        if (this._startingDaemon)
            return this._startingDaemon;
        this._startingDaemon = (async () => {
            const why = [];
            const st = await this._run(['systemctl', '--user', 'start', 'agent-workspaces.service'], 5000);
            if (st === 0 && await this._waitForSocket(4000))
                return true;
            why.push(st === 0 ? 'the systemd unit started but the socket did not appear' :
                st === -2 ? 'systemctl timed out' : 'no usable agent-workspaces.service user unit');
            const cmd = this._daemonCommand();
            if (!cmd) {
                why.push('no agent-workspaces command found (set the extension key daemon-command)');
            } else {
                const base = this._baseDir();
                GLib.mkdir_with_parents(base, 0o700);
                try {
                    GLib.spawn_async(null, ['setsid', '-f', cmd, 'daemon'], null,
                        GLib.SpawnFlags.SEARCH_PATH | GLib.SpawnFlags.STDOUT_TO_DEV_NULL | GLib.SpawnFlags.STDERR_TO_DEV_NULL,
                        null);
                } catch (e) {
                    why.push(`could not run ${cmd}: ${e.message}`);
                }
                if (await this._waitForSocket(6000))
                    return true;
                why.push(`${cmd} daemon did not open ${this._socketPath()} within 6 s`);
            }
            log(`the AgentWorkspaces service could not be started (${why.join('; ')})`);
            return false;
        })();
        try {
            return await this._startingDaemon;
        } finally {
            this._startingDaemon = null;
        }
    }

    _exportPublic(on) {
        if (!on) {
            this._pubDbus?.unexport();
            this._pubDbus = null;
            if (this._pubOwner) {
                Gio.bus_unown_name(this._pubOwner);
                this._pubOwner = null;
            }
            return;
        }
        if (this._pubDbus)
            return;
        this._pubDbus = Gio.DBusExportedObject.wrapJSObject(PUBLIC_IFACE, new ServiceApi(this));
        this._pubDbus.export(Gio.DBus.session, PUBLIC_PATH);
        this._pubOwner = Gio.bus_own_name_on_connection(Gio.DBus.session, PUBLIC_NAME,
            Gio.BusNameOwnerFlags.NONE, null, null);
    }

    // ---- test-only D-Bus interface (off unless the `test-hooks` setting is on) --------------------

    _syncTestHooks() {
        this._exportTestHooks(this._settings.get_boolean('test-hooks'));
    }

    _exportTestHooks(on) {
        if (!on) {
            this._testDbus?.unexport();
            this._testDbus = null;
            if (this._testOwner) {
                Gio.bus_unown_name(this._testOwner);
                this._testOwner = null;
            }
            return;
        }
        if (this._testDbus)
            return;
        this._testDbus = Gio.DBusExportedObject.wrapJSObject(TEST_IFACE, this);
        this._testDbus.export(Gio.DBus.session, '/dev/agentworkspaces/ShellExtension');
        this._testOwner = Gio.bus_own_name_on_connection(Gio.DBus.session, 'dev.agentworkspaces.ShellExtension.Test',
            Gio.BusNameOwnerFlags.NONE, null, null);
    }

    // D-Bus: State() -> JSON
    // `active`, `n_workspaces`, `agent`, `agents` and each window's `ws` are MUTTER's numbers (the agent row is last);
    // `shell_active` / `shell_n` are what the Shell and the other extensions see (your desktops only; a window on an agent
    // desktop is at -1 in `shell_ws`). `agent` is the agent desktop on screen, else the first.
    State() {
        const wm = this._wm();
        const m = this.model;
        const nativeIndex = ws => (!ws ? -1 : m ? m._native.index.call(ws) : ws.index());
        const wins = global.get_window_actors().map(a => a.meta_window).filter(w => w.get_window_type() === Meta.WindowType.NORMAL)
            .map(w => ({title: w.get_title(), app_id: w.get_gtk_application_id?.() ?? w.get_wm_class(), ws: nativeIndex(w.get_workspace()),
                shell_ws: w.get_workspace()?.index() ?? -1}));
        const keys = {};
        for (const k of ['switch-to-workspace-up', 'switch-to-workspace-down', 'move-to-workspace-up', 'move-to-workspace-down', 'switch-to-workspace-left', 'switch-to-workspace-right'])
            keys[k] = this._wmSettings.get_strv(k);
        const agent = m?.agent;
        return JSON.stringify({
            active: nativeIndex(wm.get_active_workspace()), n_workspaces: m ? m._native.count() : wm.n_workspaces,
            agent: agent ? nativeIndex(agent) : -1, agent_active: !!m?.agentActive,
            agents: (m?.agents ?? []).map(nativeIndex), row: m?.row ?? [], active_agent: m?.activeAgentId ?? null,
            origin: m?.origin ? nativeIndex(m.origin) : -1,
            shell_active: wm.get_active_workspace_index(), shell_n: wm.n_workspaces,
            layout_rows: wm.layout_rows, windows: wins, keys, backup: this._settings.get_string('backup'),
            slide_samples: this._transition?.lastSamples ?? [], slide_axis: this._transition?.lastAxis ?? null,
            swipe_enabled: this._swipe?.enabled ?? null,
            sliding: !!this._transition?.running, focus: global.display.focus_window?.get_title?.() ?? null, daemon_socket: this._socketPath(),
            animations: St.Settings.get().enable_animations, pointer: global.get_pointer().slice(0, 2),
            notifications: Main.messageTray.getSources().map(x => `${x.title}:${x.notifications?.length ?? 0}`),
            agent_windows: this.desktop?.describe(null) ?? [], agent_info: this.desktop?.info() ?? null,
            window_actors: global.get_window_actors().length, overview: Main.overview.visible,
            wg: [global.window_group.translation_y, global.window_group.rotation_angle_x, global.window_group.translation_z],
        });
    }

    Enter() {
        this._onEnter();
    }

    Return() {
        this._onReturn();
    }

    ClearNotifications() {
        for (const s of Main.messageTray.getSources())
            s.destroy();
    }

    HideOverview() {
        Main.overview.hide();
    }

    Screenshot(path) {
        const shot = new Shell.Screenshot();
        const stream = Gio.File.new_for_path(path).replace(null, false, Gio.FileCreateFlags.NONE, null);
        shot.screenshot(false, stream, (s, res) => {
            try {
                s.screenshot_finish(res);
            } catch (e) {
                log(`screenshot failed: ${e}`);
            }
            stream.close(null);
        });
        return path;
    }
}
