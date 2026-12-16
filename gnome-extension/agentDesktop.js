// The agents' apps as native GNOME windows on their agent desktops.
//
// An app an agent launches is an ordinary Wayland client of this GNOME Shell: its window is a real Mutter window with
// GNOME's decorations, scaling, tiling, overview, dock and Alt+Tab, on that agent workspace's own desktop in the row above
// yours. The only
// thing that makes it the agent's is how it reaches the Shell: through the AgentWorkspaces relay (aw/wlproxy.py), one
// process per app connection. Mutter sees the relay's pid on the window, and the relay's command line names the
// AgentWorkspaces workspace it serves (`--workspace <id>`).
//
// This module
//   * recognises those windows by the relay that owns them;
//   * gets each one onto the desktop of its agent workspace without it ever taking your keyboard focus, showing on your desktop or
//     announcing itself ("… is ready"). Mutter does not let a Wayland window draw until it has been shown once, and a
//     window created on a workspace you are not looking at is never shown. So a new agent window is mapped where you are
//     as a transparent window of a type that never takes focus on map (UTILITY), and right after its first frame it is
//     moved up to its agent desktop and given its real type back; the transparency is lifted only once Mutter has
//     hidden it. Menus and dialogs of agent windows (born on an agent desktop) get the same first frame by being
//     made sticky for that moment;
//   * keeps them drawing while you are on your desktops: one invisible mirror of each agent's screen (wallpaper and its
//     windows as clones, opacity 0) keeps Mutter treating the windows as visible, which is also what the capture paints;
//   * serves the AgentWorkspaces service (D-Bus): the agent's windows, a capture of its screen, window
//     actions. Input does not go through here at all: the relay delivers it to the app (see aw/wlproxy.py).
//
// What this is NOT: isolation. The agent's apps run as you, with your files, network and devices. The workspace keeps
// their windows, keyboard focus and input apart from yours; it is not a security boundary.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Mtk from 'gi://Mtk';
import Shell from 'gi://Shell';

import * as Background from 'resource:///org/gnome/shell/ui/background.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const FOCUSABLE_TYPES = [Meta.WindowType.NORMAL, Meta.WindowType.DIALOG, Meta.WindowType.MODAL_DIALOG];
const TYPE_NAMES = Object.fromEntries(Object.entries(Meta.WindowType).map(([k, v]) => [v, k.toLowerCase()]));
const SETTLE_TIMEOUT_MS = 1500;      // a transparent agent window that Mutter has not hidden by then is shown anyway

function log(msg) {
    console.log(`[agent-workspaces] ${msg}`);
}

function readText(path) {
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        return ok ? new TextDecoder().decode(bytes) : null;
    } catch (e) {
        return null;
    }
}

/** The AgentWorkspaces workspace id a relay process serves (from its command line), or null for any other process. */
export function relayWorkspaceOf(pid) {
    if (!(pid > 0))
        return null;
    const text = readText(`/proc/${pid}/cmdline`);
    if (!text)
        return null;
    const args = text.split('\0');
    if (!args.includes('aw.wlproxy') || !args.includes('serve'))
        return null;
    const i = args.indexOf('--workspace');
    return i >= 0 && args[i + 1] ? args[i + 1] : null;
}

// ---- the agent's screen: an invisible mirror that keeps its windows drawing and is what a capture paints ----------

// The agent desktops ({id, ws}) and where Down led when the extension was last disabled. Module state survives
// disable/enable within one shell (GNOME Shell keeps an extension's modules loaded); a new login starts without it, and
// without agent windows.
let remembered = [];
let memory = null;

/** Called by the extension just before it gives the agent desktops back to GNOME. */
export function rememberAgentDesktops(entries, where) {
    remembered = entries ?? [];
    memory = where ?? null;
}

export function rememberedPlace() {
    const m = memory;
    memory = null;
    return m;
}

class AgentMirror {
    constructor(desktop, wsId) {
        this._desktop = desktop;
        this.wsId = wsId;
        this._clones = new Map();          // window actor -> clone
        this._monitorIndex = -1;
        this.actor = new Clutter.Actor({opacity: 0, reactive: false, clip_to_allocation: true});
        this.actor.set_offscreen_redirect?.(Clutter.OffscreenRedirect.NEVER);
        Shell.util_set_hidden_from_pick(this.actor, true);
        this._bgGroup = new Meta.BackgroundGroup();
        this.actor.add_child(this._bgGroup);
        this._buildBackground();
        Main.layoutManager.uiGroup.add_child(this.actor);
    }

    _buildBackground() {
        this._bgManager?.destroy();
        const mon = this._desktop.monitor;
        this._monitorIndex = mon.index;
        this.actor.set_position(mon.x, mon.y);
        this.actor.set_size(mon.width, mon.height);
        this._bgManager = new Background.BackgroundManager({
            container: this._bgGroup,
            monitorIndex: mon.index,
            controlPosition: false,
        });
    }

    monitorsChanged() {
        this._buildBackground();
        this.sync();
    }

    /** Clones for exactly this agent's windows on its desktop, in Mutter's stacking order. */
    sync() {
        const wanted = this._desktop.windowsOf(this.wsId, {onAgentOnly: true});
        const actors = global.display.sort_windows_by_stacking(wanted)
            .map(w => w.get_compositor_private()).filter(a => a);
        const keep = new Set(actors);
        for (const [a, clone] of this._clones) {
            if (!keep.has(a)) {
                clone.destroy();
                this._clones.delete(a);
            }
        }
        let below = this._bgGroup;
        for (const a of actors) {
            let clone = this._clones.get(a);
            if (!clone) {
                clone = new Clutter.Clone({source: a, reactive: false});
                this._clones.set(a, clone);
                this.actor.add_child(clone);
                a.connectObject('destroy', () => {
                    this._clones.get(a)?.destroy();
                    this._clones.delete(a);
                }, this);
            }
            this.actor.set_child_above_sibling(clone, below);
            below = clone;
        }
        this._place();
    }

    _place() {
        const mon = this._desktop.monitor;
        for (const [a, clone] of this._clones)
            clone.set_position(a.x - mon.x, a.y - mon.y);
    }

    /** Paint the agent's screen (agent coordinates: the agent monitor's logical pixels) into a PNG file. */
    async capture(path, region, scale) {
        this.sync();
        const mon = this._desktop.monitor;
        let [x, y, w, h] = region ?? [0, 0, mon.width, mon.height];
        x = Math.max(0, Math.min(Math.floor(x), mon.width - 1));
        y = Math.max(0, Math.min(Math.floor(y), mon.height - 1));
        w = Math.max(1, Math.min(Math.ceil(w), mon.width - x));
        h = Math.max(1, Math.min(Math.ceil(h), mon.height - y));
        const ui = Main.layoutManager.uiGroup;
        ui.set_child_above_sibling(this.actor, null);
        this.actor.opacity = 255;
        let content;
        try {
            const rect = new Mtk.Rectangle({x: mon.x + x, y: mon.y + y, width: w, height: h});
            content = global.stage.paint_to_content(rect, scale, null, Clutter.PaintFlag.NO_CURSORS);
        } finally {
            this.actor.opacity = 0;
        }
        const tex = content.get_texture();
        const file = Gio.File.new_for_path(path);
        const stream = file.replace(null, false, Gio.FileCreateFlags.PRIVATE | Gio.FileCreateFlags.REPLACE_DESTINATION, null);
        try {
            await new Promise((resolve, reject) => Shell.Screenshot.composite_to_stream(tex, 0, 0, -1, -1, 1, null, 0, 0, 1,
                stream, (_o, res) => {
                    try {
                        Shell.Screenshot.composite_to_stream_finish(res);
                        resolve();
                    } catch (e) {
                        reject(e);
                    }
                }));
        } finally {
            stream.close(null);
        }
        return {width: tex.get_width(), height: tex.get_height(), x, y, w, h};
    }

    destroy() {
        for (const [a, clone] of this._clones) {
            a.disconnectObject(this);
            clone.destroy();
        }
        this._clones.clear();
        this._bgManager?.destroy();
        this._bgManager = null;
        this.actor.destroy();
    }
}

// ---- the module ------------------------------------------------------------------------------------------------

export class AgentDesktop {
    /** @param {object} ext the extension: .model (WorkspaceModel) */
    constructor(ext) {
        this._ext = ext;
        this._model = ext.model;
        this._windows = new Map();         // Meta.Window -> {wsId, type?, stuck, settled}
        this._mirrors = new Map();         // wsId -> AgentMirror
        this._syncLater = 0;
    }

    enable() {
        global.display.connectObject(
            'window-created', (_d, w) => this._onWindowCreated(w),
            'window-demands-attention', (_d, w) => this._quietAttention(w),
            'window-marked-urgent', (_d, w) => this._quietAttention(w),
            'restacked', () => this._queueSync(),
            this);
        global.workspace_manager.connectObject('active-workspace-changed', () => this._queueSync(), this);
        this._modelIds = [
            this._model.connect('agent-changed', () => this._queueSync()),
            this._model.connect('desktops-lost', (_m, ids) => this._bringBack(ids)),
        ];
        Main.layoutManager.connectObject('monitors-changed', () => {
            for (const m of this._mirrors.values())
                m.monitorsChanged();
        }, this);
        // windows that already exist (the extension was re-enabled, e.g. after an update): they are past their first frame
        for (const a of global.get_window_actors()) {
            const w = a.meta_window;
            const wsId = this._agentIdOf(w);
            if (wsId)
                this._track(w, {wsId, stuck: false, settled: true});
        }
        this._queueSync();
    }

    disable() {
        global.display.disconnectObject(this);
        global.workspace_manager.disconnectObject(this);
        Main.layoutManager.disconnectObject(this);
        for (const id of this._modelIds)
            this._model.disconnect(id);
        if (this._syncLater) {
            global.compositor.get_laters().remove(this._syncLater);
            this._syncLater = 0;
        }
        for (const [w, rec] of this._windows) {
            w.disconnectObject(this);
            if (rec.shownId) {
                w.disconnect(rec.shownId);
                rec.shownId = 0;
            }
            if (rec.laterId) {
                global.compositor.get_laters().remove(rec.laterId);
                rec.laterId = 0;
            }
            if (!rec.settled) {
                // half-placed: back to what the app asked for (it stays wherever it is now, as an ordinary window)
                try {
                    if (rec.stuck)
                        w.unstick();
                    if (rec.type !== undefined)
                        w.set_type(rec.type);
                } catch (e) {
                    log(`agent window ${w.get_title()}: ${e}`);
                }
            }
            this._finishSettle(w, rec, true);   // also ends a pending reveal: nothing stays transparent
        }
        this._windows.clear();
        for (const m of this._mirrors.values())
            m.destroy();
        this._mirrors.clear();
    }

    _centerNew() {
        this._mutterSettings ??= new Gio.Settings({schema_id: 'org.gnome.mutter'});
        return this._mutterSettings.get_boolean('center-new-windows');
    }

    /** The monitor an agent's screen is (agent coordinates are its logical pixels): the primary one. */
    get monitor() {
        return Main.layoutManager.primaryMonitor ?? Main.layoutManager.monitors[0];
    }

    isAgentWindow(w) {
        return this._windows.has(w);
    }

    /** Agent windows of workspace wsId (all agents' with wsId null); with onAgentOnly, those on their own desktop. */
    windowsOf(wsId, {onAgentOnly = false} = {}) {
        const out = [];
        for (const [w, rec] of this._windows) {
            if (wsId && rec.wsId !== wsId)
                continue;
            if (onAgentOnly && !this._onOwnDesktop(w, rec))
                continue;
            out.push(w);
        }
        return out;
    }

    _onOwnDesktop(w, rec) {
        const own = this._model.workspaceFor(rec.wsId);
        return !!own && w.located_on_workspace(own) && !w.is_on_all_workspaces();
    }

    /**
     * The agent desktops a previous enable left behind, as {id, ws}: the ones this extension last had (disabled and
     * enabled again in this shell: an update), except those that now hold only your windows. Without that memory only the
     * unambiguous case: the last occupied workspaces, holding nothing but agent windows, that you are not on.
     */
    orphanedDesktops() {
        const native = this._model._native;
        const all = Array.from({length: native.count()}, (_, i) => native.at(i));
        const windows = ws => ws.list_windows().filter(w => !w.is_on_all_workspaces());
        const kept = remembered.filter(({ws}) => all.includes(ws) &&
            (!windows(ws).length || windows(ws).some(w => this._agentIdOf(w))));
        remembered = [];
        if (kept.length)
            return kept;
        const out = [];
        let i = all.length - 1;
        while (i > 0 && !windows(all[i]).length)
            i--;                       // GNOME has appended its trailing empty desktop after them meanwhile
        for (; i > 0; i--) {
            const wins = windows(all[i]);
            if (!wins.length || !wins.every(w => this._agentIdOf(w)) ||
                global.workspace_manager.get_active_workspace() === all[i])
                break;
            out.unshift({id: this._agentIdOf(wins[0]), ws: all[i]});
        }
        return out;
    }

    _agentIdOf(w) {
        try {
            if (!w || w.get_client_type() !== Meta.WindowClientType.WAYLAND)
                return null;
            return relayWorkspaceOf(w.get_pid());
        } catch (e) {
            return null;
        }
    }

    _track(w, rec) {
        this._windows.set(w, rec);
        w.connectObject(
            'unmanaged', () => {
                if (rec.laterId) {
                    global.compositor.get_laters().remove(rec.laterId);
                    rec.laterId = 0;
                }
                if (rec.revealTimer) {
                    GLib.source_remove(rec.revealTimer);
                    rec.revealTimer = 0;
                }
                this._windows.delete(w);
                this._queueSync();
            },
            'workspace-changed', () => this._queueSync(),
            'notify::demands-attention', () => this._quietAttention(w),
            this);
    }

    // ---- a new agent window: to its agent desktop without a flicker or a focus change ---------------------------

    _onWindowCreated(w) {
        const wsId = this._agentIdOf(w);
        if (!wsId)
            return;
        const own = this._model.ensureAgent(wsId);   // the service's row may not have arrived yet
        const rec = {wsId, stuck: false, settled: false, type: undefined};
        this._track(w, rec);
        const type = w.get_window_type();
        if (FOCUSABLE_TYPES.includes(type)) {
            rec.type = type;
            w.set_type(Meta.WindowType.UTILITY);   // never takes the keyboard on map, no map animation
        }
        const actor = w.get_compositor_private();
        const wm = global.workspace_manager;
        if (wm.get_active_workspace() !== own) {
            if (actor)
                actor.opacity = 0;
            const born = w.get_workspace();
            if (born !== wm.get_active_workspace() && this._model.isAgent(born) && !w.is_on_all_workspaces()) {
                // a menu or dialog of an agent window is born on a hidden agent desktop: sticky for its first frame
                w.stick();
                rec.stuck = true;
            }
        }
        rec.shownId = w.connect('shown', () => {
            w.disconnect(rec.shownId);
            rec.shownId = 0;
            // Not inside 'shown': Mutter is still running its own showing pass, and a workspace change made now is lost.
            rec.laterId = global.compositor.get_laters().add(Meta.LaterType.BEFORE_REDRAW, () => {
                rec.laterId = 0;
                this._settle(w, rec);
                return GLib.SOURCE_REMOVE;
            });
        });
    }

    _settle(w, rec) {
        if (!this._windows.has(w) || rec.settled)
            return;
        try {
            if (rec.stuck)
                w.unstick();
            const parent = w.get_transient_for();
            // a menu or dialog goes where its window is (normally the agent desktop); a main window goes up to the
            // desktop of its agent workspace (made again if it was removed while this window was on its way)
            const target = parent ? parent.get_workspace() : this._model.ensureAgent(rec.wsId);
            if (target && !parent && w.get_workspace() !== target)
                w.change_workspace(target);
            else if (target && parent && !w.located_on_workspace(target))
                w.change_workspace(target);
            if (!parent && this.monitor && w.get_monitor() !== this.monitor.index)
                w.move_to_monitor(this.monitor.index);
            if (rec.type !== undefined)
                w.set_type(rec.type);
            // Mutter placed it as the utility window it was for its first frame; a main window is placed where Mutter places
            // yours: centred when "center-new-windows" is on (it is in GNOME), else where Mutter put it.
            if (!parent && rec.type === Meta.WindowType.NORMAL && this._centerNew() && !(w.is_maximized?.() ?? false) &&
                !w.is_fullscreen() && this.monitor) {
                const wa = w.get_work_area_for_monitor(this.monitor.index);
                const f = w.get_frame_rect();
                w.move_frame(true, wa.x + Math.max(0, Math.floor((wa.width - f.width) / 2)),
                    wa.y + Math.max(0, Math.floor((wa.height - f.height) / 2)));
            }
        } catch (e) {
            log(`could not place agent window ${w.get_title()}: ${e}`);
        }
        this._finishSettle(w, rec, false);
        this._queueSync();
    }

    _finishSettle(w, rec, now) {
        rec.settled = true;
        const actor = w.get_compositor_private();
        if (!actor || actor.opacity === 255)
            return;
        const reveal = () => {
            if (rec.revealTimer) {
                GLib.source_remove(rec.revealTimer);
                rec.revealTimer = 0;
            }
            actor.disconnectObject(rec);
            actor.opacity = 255;
        };
        // It may be visible on your workspace until Mutter's next showing pass hides it: transparent until then.
        if (now || !actor.visible || global.workspace_manager.get_active_workspace() === w.get_workspace()) {
            reveal();
            return;
        }
        actor.connectObject('notify::visible', () => {
            if (!actor.visible)
                reveal();
        }, rec);
        rec.revealTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SETTLE_TIMEOUT_MS, () => {
            rec.revealTimer = 0;
            reveal();
            return GLib.SOURCE_REMOVE;
        });
    }

    // An agent window never announces itself ("… is ready", dock urgency): it is not asking YOU for anything.
    _quietAttention(w) {
        if (!this._windows.has(w))
            return;
        try {
            if (w.demands_attention || w.urgent)
                w.unset_demands_attention();
        } catch (e) { /* gone */ }
        for (const s of Main.messageTray.getSources()) {
            if (s._window === w)
                s.destroy();
        }
    }

    // Mutter removed an agent desktop by itself (you lowered a fixed number of workspaces) and moved its windows to a
    // neighbour, which can be a desktop of yours: they go back up to the rebuilt desktop of their agent workspace.
    _bringBack(ids) {
        for (const id of ids) {
            for (const w of this.windowsOf(id)) {
                if (!this._windows.get(w).settled || w.get_transient_for())
                    continue;                       // still on its way up; a dialog follows its window
                const own = this._model.ensureAgent(id);
                if (!w.located_on_workspace(own))
                    w.change_workspace(own);
            }
        }
        this._queueSync();
    }

    // ---- mirrors ---------------------------------------------------------------------------------------------

    _queueSync() {
        if (this._syncLater)
            return;
        this._syncLater = global.compositor.get_laters().add(Meta.LaterType.BEFORE_REDRAW, () => {
            this._syncLater = 0;
            this._syncMirrors();
            return GLib.SOURCE_REMOVE;
        });
    }

    _syncMirrors() {
        const ids = new Set([...this._windows.values()].map(r => r.wsId));
        for (const [id, m] of this._mirrors) {
            if (!ids.has(id)) {
                m.destroy();
                this._mirrors.delete(id);
            }
        }
        for (const id of ids) {
            let m = this._mirrors.get(id);
            if (!m) {
                m = new AgentMirror(this, id);
                this._mirrors.set(id, m);
            }
            m.sync();
        }
    }

    _mirror(wsId) {
        let m = this._mirrors.get(wsId);
        if (!m) {
            m = new AgentMirror(this, wsId);
            this._mirrors.set(wsId, m);
        }
        return m;
    }

    // ---- what the service asks ---------------------------------------------------------------------------------

    describe(wsId) {
        const mon = this.monitor;
        const wins = global.display.sort_windows_by_stacking(this.windowsOf(wsId)).reverse();   // top-most first
        return wins.map((w, i) => {
            const r = w.get_frame_rect();
            const parent = w.get_transient_for();
            const rec = this._windows.get(w);
            return {
                id: w.get_stable_sequence(), title: w.get_title() ?? '', app_id: w.get_gtk_application_id?.() ?? w.get_wm_class() ?? '',
                relay_pid: w.get_pid(), type: TYPE_NAMES[rec?.type ?? w.get_window_type()] ?? 'normal',
                transient_for: parent ? parent.get_stable_sequence() : null,
                frame: [r.x - mon.x, r.y - mon.y, r.width, r.height], stack: i,
                on_agent_workspace: !!rec && this._onOwnDesktop(w, rec),
                minimized: w.minimized, maximized: w.is_maximized?.() ?? false, fullscreen: w.is_fullscreen(),
                focused: w.has_focus(), settled: !!rec?.settled,
            };
        });
    }

    info() {
        const mon = this.monitor;
        const ok = !!this._model;
        return {
            shell_pid: new Gio.Credentials().get_unix_pid(),
            wayland_display: GLib.getenv('WAYLAND_DISPLAY'),
            monitor: mon ? {index: mon.index, x: mon.x, y: mon.y, width: mon.width, height: mon.height,
                scale: mon.geometry_scale ?? 1} : null,
            agent_workspace: ok && this._model.hasAgent, agent_active: ok && this._model.agentActive,
            agent_windows: this._windows.size,
            row_version: 2, row: ok ? this._model.row : [], active_agent: ok ? this._model.activeAgentId : null,
        };
    }

    capture(wsId, path, opts) {
        if (!GLib.path_is_absolute(path))
            throw new Error('the capture path must be absolute');
        const scale = Math.max(0.05, Math.min(Number(opts.scale) || 1, 4));
        return this._mirror(wsId).capture(path, opts.region ?? null, scale);
    }

    _window(wsId, id) {
        const w = this.windowsOf(wsId).find(x => x.get_stable_sequence() === id);
        if (!w)
            throw new Error(`no window ${id} of this agent workspace`);
        return w;
    }

    windowAction(wsId, id, action, args) {
        const w = this._window(wsId, id);
        const t = global.get_current_time();
        const mon = this.monitor;
        switch (action) {
        case 'raise':
        case 'focus':
            // Raised among the agent's windows. Never Mutter's keyboard focus: that is yours (the relay gives the app its
            // keyboard). A minimized window comes back first.
            if (w.minimized)
                w.unminimize();
            w.raise();
            break;
        case 'close':
            w.delete(t);
            break;
        case 'maximize':
            w.maximize();
            break;
        case 'unmaximize':
        case 'restore':
            if (w.is_fullscreen())
                w.unmake_fullscreen();
            w.unmaximize();
            break;
        case 'minimize':
            w.minimize();
            break;
        case 'unminimize':
            w.unminimize();
            break;
        case 'fullscreen':
            w.make_fullscreen();
            break;
        case 'unfullscreen':
            w.unmake_fullscreen();
            break;
        case 'move_resize': {
            const r = w.get_frame_rect();
            const x = args.x ?? (r.x - mon.x);
            const y = args.y ?? (r.y - mon.y);
            const width = args.width ?? r.width;
            const height = args.height ?? r.height;
            if (w.is_fullscreen())
                w.unmake_fullscreen();
            if (w.is_maximized?.())
                w.unmaximize();
            w.move_resize_frame(false, Math.round(mon.x + x), Math.round(mon.y + y), Math.round(width), Math.round(height));
            break;
        }
        default:
            throw new Error(`unknown window action ${action}`);
        }
        this._queueSync();
        return {id, action};
    }
}
