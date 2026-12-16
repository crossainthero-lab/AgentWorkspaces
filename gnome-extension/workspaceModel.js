// The workspace model: what GNOME (and every extension) sees as "the workspaces" is only YOUR desktops.
//
// Every agent desktop has to be a real Mutter workspace, because that is how an agent's own windows are shown on their own
// desktop and kept away from yours. But GNOME Shell has no idea of a second layer: everything it draws or counts is one
// row of workspaces numbered 0..n-1: the overview thumbnails, the big workspace view, the switcher popup, the swipe and
// the switch animation, dynamic-workspace management, the Alt+Tab and dock window lists, and extensions such as Desktop
// Cube (a cube with n faces) or Tiling Shell (a layout per workspace).
//
// So the agent desktops are taken out of that world at its root, not hidden in each place that draws it. This module
// answers every question the Shell's JavaScript asks about workspaces as if they did not exist:
//
//   n_workspaces / get_n_workspaces()   the count of personal workspaces
//   get_workspace_by_index(i)           the i-th personal workspace (an agent one is reachable only as index -1)
//   Workspace.index()                   the position in the personal row; -1 for an agent desktop
//   get_active_workspace_index()        the personal row's own "current" desktop; while you are up in the agent row
//                                       that stays the desktop you came from (which also protects it from dynamic
//                                       workspace removal)
//   get_neighbor(direction)             never leads from your desktops into the agent row, and never out of it: Left and
//                                       Right stay inside the row you are in
//   append_new_workspace()              new desktops always join the personal row (the agent row stays last)
//   reorder_workspace / change_workspace_by_index   indices mean personal positions
//
// One thing has to be mirrored, because the Shell does it by walking the workspaces it counts: the top bar's and the dock's
// struts (LayoutManager sets them on workspaces 0..n-1). The agent desktops get the same struts as yours, or a maximized
// agent window would cover the top bar.
//
// What is NOT hidden: the native workspaces themselves. get_active_workspace() is truthful (it is an agent desktop while
// you are up there), windows know their workspace, and Mutter keeps an agent's windows on it. Nothing here touches a
// window.
//
// The agent row is one native workspace per agent workspace the service runs (setRow), in the service's order, as a
// contiguous suffix of Mutter's list, so personal indices are the same numbers in Mutter and in the Shell. Once the shell
// has started there is always at least one agent desktop: while the service runs none, it is a placeholder (id null) that
// the first agent workspace takes over. A desktop whose agent workspace is gone is removed once no window is left on it.
//
// With no agent desktop this layer is a pure pass-through.

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import St from 'gi://St';

import {InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Signals from 'resource:///org/gnome/shell/misc/signals.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const COUNT_PROPERTIES = ['n_workspaces', 'nWorkspaces', 'n-workspaces'];
const RETRY_MS = 300;      // a desktop that cannot be removed yet because a switch is still on screen

/**
 * main.js keeps one adjustment whose `upper` is the number of workspaces, and does not export it. Everything that follows
 * the count by an adjustment (createWorkspacesAdjustment) is bound to it: asking for one shows which object that is.
 */
function sharedWorkspacesAdjustment() {
    const proto = St.Adjustment.prototype;
    const hadOwn = Object.hasOwn(proto, 'bind_property');
    const bind = proto.bind_property;
    const probe = new St.Widget();
    let shared = null;
    proto.bind_property = function (...args) {
        shared ??= this;
        return bind.apply(this, args);
    };
    try {
        Main.createWorkspacesAdjustment(probe);
    } finally {
        if (hadOwn)
            proto.bind_property = bind;
        else
            delete proto.bind_property;
        probe.destroy();
    }
    return shared;
}

export class WorkspaceModel extends Signals.EventEmitter {
    /**
     * @param {object} hooks busy(): a switch animation of ours is on screen; canSwitch(): the session allows switching
     *   workspaces (not on the lock screen).
     */
    constructor({busy = () => false, canSwitch = () => true} = {}) {
        super();
        this._busy = busy;
        this._canSwitch = canSwitch;
        this._agents = [];             // the agent row, in order: {id: string|null, ws: Meta.Workspace, gone, watch}
        this._wanted = null;           // the ids of the last setRow(), to rebuild the row if Mutter drops a desktop
        this._lost = new Set();        // agent workspaces whose desktop Mutter dropped, until the row is rebuilt
        this._pending = -1;            // native index an agent desktop is about to get (while it is being created)
        this._appending = 0;           // > 0 while a personal desktop is being appended
        this._removing = false;
        this._sweepId = 0;
        this._healId = 0;
        this._lastPersonal = null;     // the personal desktop that was active last: where "down" leads from the agent row
        this._lastFocus = null;        // the window that had the keyboard on it
        this._struts = null;           // the struts the Shell last set on a desktop (also given to the agent desktops)
        this._inAgent = false;
        this._activeAgent = null;      // the agent desktop that is on screen, or null
        this._agentScope = 0;          // > 0 while asIfAgentCurrent() runs
        this._injections = new InjectionManager();
        this._accessors = null;
        this._count = null;            // the Shell's shared count adjustment and the top bar's dots, once corrected
        this._wmSignals = [];
        this._displaySignals = [];
        this._installed = false;
    }

    // ---- what the rest of the extension asks -----------------------------------------------------------

    /** The agent desktop on screen, else the first one; null before there is any. */
    get agent() {
        this._validate();
        const active = global.workspace_manager.get_active_workspace();
        return (this._agents.find(a => a.ws === active) ?? this._agents[0])?.ws ?? null;
    }

    /** The agent desktops, left to right. */
    get agents() {
        this._validate();
        return this._agents.map(a => a.ws);
    }

    /** The agent workspace id of each desktop of the row, left to right (null: the placeholder). */
    get row() {
        this._validate();
        return this._agents.map(a => a.id);
    }

    get hasAgent() {
        return !!this.agent;
    }

    isAgent(ws) {
        return this.agentIndex(ws) >= 0;
    }

    /** Position of a desktop in the agent row, or -1. */
    agentIndex(ws) {
        if (!ws)
            return -1;
        this._validate();
        return this._agents.findIndex(a => a.ws === ws);
    }

    /** The desktop of an agent workspace id, or null. */
    workspaceFor(id) {
        this._validate();
        return (id && this._agents.find(a => a.id === id)?.ws) || null;
    }

    /** True while an agent desktop is the one Mutter has active: you are up in the agent row. */
    get agentActive() {
        return this.isAgent(global.workspace_manager.get_active_workspace());
    }

    /** The agent workspace id of the desktop on screen (null on your desktops and on the placeholder). */
    get activeAgentId() {
        const active = global.workspace_manager.get_active_workspace();
        return this._agents.find(a => a.ws === active)?.id ?? null;
    }

    /** The row as {id, ws}, for whoever takes it back after a disable/enable. */
    entries() {
        this._validate();
        return this._agents.map(({id, ws}) => ({id, ws}));
    }

    /** The personal desktop to return to: the one that was active before the agent row (null if it is gone). */
    get origin() {
        const o = this._lastPersonal;
        return o && this._isPersonalAlive(o) ? o : null;
    }

    /** The window that had the keyboard on a personal desktop, last time. */
    get originFocus() {
        const w = this._lastFocus;
        const o = this.origin;
        if (!w || !o)
            return null;
        try {
            return w.located_on_workspace(o) ? w : null;
        } catch (e) {
            return null;
        }
    }

    /**
     * Run fn with get_active_workspace_index() answering -1 (an agent desktop's index) while you are up there, instead
     * of the desktop you came from. For code that compares "the current index" with a window's workspace index to decide
     * what is on screen (the dock's intellihide): up there, what is on screen is an agent desktop.
     */
    asIfAgentCurrent(fn) {
        this._agentScope++;
        try {
            return fn();
        } finally {
            this._agentScope--;
        }
    }

    /** The personal workspaces, in order (what the Shell calls "the workspaces"). */
    personalWorkspaces() {
        const hidden = this._hidden();
        const out = [];
        for (let i = 0, n = this._native.count(); i < n; i++) {
            if (!hidden.includes(i))
                out.push(this._native.at(i));
        }
        return out;
    }

    /** Position of a personal workspace in the personal row; -1 for an agent desktop or a stranger. */
    personalIndex(ws) {
        if (!ws)
            return -1;
        return this._toPersonal(this._nativeIndex(ws));
    }

    /** A native index (from a Mutter signal) as a position in the personal row; -1 for an agent desktop. */
    toPersonalIndex(nativeIndex) {
        return this._toPersonal(nativeIndex);
    }

    /** A personal desktop to land on when the one you came from is gone: the one at the same place in the row. */
    fallbackPersonal() {
        const p = this.personalWorkspaces();
        if (!p.length)
            return null;
        return p[Math.max(0, Math.min(this._lastPersonalIndex ?? 0, p.length - 1))];
    }

    /** The workspace Mutter calls index i (an index from a Mutter signal, e.g. switch-workspace), agent ones included. */
    nativeAt(i) {
        return i >= 0 && i < this._native.count() ? this._native.at(i) : null;
    }

    // ---- the agent row --------------------------------------------------------------------------------

    /** The desktop of agent workspace `id`, created if needed. Without an id: the first desktop of the row. */
    ensureAgent(id = null) {
        this._validate();
        if (id === null) {
            if (!this._agents.length) {
                this._append(null);
                this.emit('agent-changed');
            }
            return (this._agents.find(a => !a.gone) ?? this._agents[0]).ws;
        }
        const had = this._agents.find(a => a.id === id);
        if (had)
            return had.ws;
        const entry = this._bind(id);
        this.emit('agent-changed');
        return entry.ws;
    }

    /** Make the row show exactly these agent workspaces, in this order. Never switches to a new desktop. */
    setRow(ids) {
        this._validate();
        const wanted = [...new Set(ids)];
        this._wanted = wanted;
        for (const a of this._agents) {
            a.gone = a.id !== null && !wanted.includes(a.id);
            if (!a.gone)
                this._unwatch(a);
        }
        for (const id of wanted)
            this._bind(id);
        if (!this._agents.length)
            this._append(null);
        // the service's order; a desktop that still has to go keeps roughly its place until it is empty
        const order = wanted.map(id => this._agents.find(a => a.id === id));
        this._agents.forEach((a, i) => {
            if (!order.includes(a))
                order.splice(Math.min(i, order.length), 0, a);
        });
        this._agents = order;
        this._order();
        this.sweep();
        this.emit('agent-changed');
    }

    /** Take existing workspaces back as agent desktops: the ones a previous enable left behind (the extension is
     *  re-enabled after an update, a screen lock or another extension being turned off). */
    adopt(entries) {
        this._validate();
        const mine = [];
        for (const {id, ws} of entries) {
            if (!ws || this._nativeIndex(ws) < 0 || this.isAgent(ws) ||
                [...this._agents, ...mine].some(a => a.ws === ws || a.id === (id ?? null)))
                continue;
            mine.push({id: id ?? null, ws, gone: false, watch: 0});
        }
        if (!mine.length)
            return;
        // To the end of Mutter's list BEFORE they are hidden, while every consumer still sees what it counts. GNOME's
        // overview sorts its views by index() on a reorder and can only lose a block at the END: hiding first, or hiding
        // a desktop in the middle, leaves it with a hole and the overview can no longer be closed. Nothing moves (and no
        // signal is sent) when they are the last ones already, as after a screen lock.
        const theirs = new Set(mine.map(a => a.ws));
        const order = [];
        for (let i = 0, n = this._native.count(); i < n; i++) {
            const ws = this._native.at(i);
            if (!theirs.has(ws))
                order.push(ws);
        }
        order.push(...theirs);
        order.forEach((ws, i) => {
            if (this._native.at(i) !== ws)
                this._native.reorder.call(global.workspace_manager, ws, i);
        });
        this._agents.push(...mine);
        if (this._struts)
            mine.forEach(a => this._native.setStruts.call(a.ws, this._struts));
        this._onActiveChanged(true);   // you may be on one: then you are up in the agent row
        // every consumer counted them as desktops until now
        try {
            global.workspace_manager.notify('n-workspaces');
        } catch (e) { /* shutting down */ }
        Main.layoutManager._queueUpdateRegions?.();
        this.emit('agent-changed');
    }

    /** Where Down leads and what had the keyboard there: for the next enable in this shell. */
    memory() {
        return {origin: this.origin, index: this._lastPersonalIndex, focus: this.originFocus};
    }

    /** Enabled again while you are up in the agent row: Down still leads to the desktop you came from. */
    recall(memory) {
        if (!memory || !this.agentActive)
            return;
        this._lastPersonal = memory.origin && this._isPersonalAlive(memory.origin) ? memory.origin : null;
        this._lastPersonalIndex = this._lastPersonal ? this.personalIndex(this._lastPersonal) : memory.index;
        this._lastFocus = memory.focus;
    }

    /**
     * Remove the desktops whose agent workspace is gone, as far as that is possible now: only an empty one (Mutter would
     * move its windows to a neighbour). If you are looking at it you are first taken to the agent desktop next to it; the
     * last desktop of the row is not removed but becomes the placeholder again.
     */
    sweep() {
        if (!this._installed)
            return;
        this._validate();
        let retry = false;
        let changed = false;
        for (const a of this._agents.filter(x => x.gone)) {
            if (a.ws.list_windows().some(w => !w.is_on_all_workspaces())) {
                a.watch ||= a.ws.connect('window-removed', () => this._sweepSoon(0));
                continue;
            }
            if (this._agents.length === 1) {
                this._unwatch(a);
                a.id = null;
                a.gone = false;
                changed = true;
                continue;
            }
            if (this._busy()) {
                retry = true;
                continue;
            }
            if (global.workspace_manager.get_active_workspace() === a.ws) {
                if (!this._canSwitch())
                    continue;                       // the extension sweeps again after unlocking
                const i = this._agents.indexOf(a);
                const near = this._agents.filter(x => x !== a)
                    .sort((x, y) => (x.gone - y.gone) ||
                        (Math.abs(this._agents.indexOf(x) - i) - Math.abs(this._agents.indexOf(y) - i)))[0];
                near.ws.activate(global.get_current_time());
                retry = true;
                continue;
            }
            this._remove(a);
            changed = true;
        }
        if (retry)
            this._sweepSoon(RETRY_MS);
        if (changed)
            this.emit('agent-changed');
    }

    // ---- install / uninstall -----------------------------------------------------------------------------

    install() {
        if (this._installed)
            return;
        this._installed = true;
        const WM = Meta.WorkspaceManager.prototype;
        const WS = Meta.Workspace.prototype;
        const WIN = Meta.Window.prototype;
        const wm = global.workspace_manager;
        const model = this;

        // Properties are resolved lazily by GJS: make sure all three spellings exist on the prototype.
        for (const p of COUNT_PROPERTIES)
            void wm[p];
        this._accessors = COUNT_PROPERTIES.map(p => [p, Object.getOwnPropertyDescriptor(WM, p)]);

        // The raw functions, captured before any override is installed (the overrides replace the prototype entries).
        const rawCount = WM.get_n_workspaces;
        const rawAt = WM.get_workspace_by_index;
        const native = this._native = {
            count: () => rawCount.call(wm),
            at: i => rawAt.call(wm, i),
            index: WS.index,
            append: WM.append_new_workspace,
            reorder: WM.reorder_workspace,
            remove: WM.remove_workspace,
            setStruts: WS.set_builtin_struts,
        };

        const personalCount = () => native.count() - model._hidden().length;
        for (const p of COUNT_PROPERTIES) {
            Object.defineProperty(WM, p, {
                configurable: true,
                enumerable: true,
                get() {
                    return personalCount();
                },
            });
        }

        const inj = this._injections;
        inj.overrideMethod(WM, 'get_n_workspaces', () => function () {
            return personalCount();
        });
        inj.overrideMethod(WM, 'get_workspace_by_index', original => function (i) {
            const hidden = model._hidden();
            if (!hidden.length)
                return original.call(this, i);
            if (i === -1)
                return model.agent;
            // While a desktop of yours is being appended it is behind the agent row for a moment, and `workspace-added`
            // names it by Mutter's index (Tiling Shell looks it up by that number): that number finds it too.
            if (model._appending && i === native.count() - 1)
                return original.call(this, i);
            if (i < 0 || i >= native.count() - hidden.length)
                return null;
            return original.call(this, model._toNative(i, hidden));
        });
        inj.overrideMethod(WM, 'get_active_workspace_index', original => function () {
            if (!model._hidden().length)
                return original.call(this);
            if (model.isAgent(this.get_active_workspace()))
                return model._agentScope > 0 ? -1 : model._originIndex();
            return model._toPersonal(original.call(this));
        });
        inj.overrideMethod(WM, 'append_new_workspace', original => function (activate, timestamp) {
            let ws;
            model._appending++;
            try {
                ws = original.call(this, activate, timestamp);
            } finally {
                model._appending--;
            }
            // Mutter put it behind the agent row: it belongs at the end of yours.
            const at = native.count() - 1 - model._agents.length;
            if (model._agents.length && native.at(at) !== ws)
                native.reorder.call(this, ws, at);
            model._order();
            return ws;
        });
        inj.overrideMethod(WM, 'reorder_workspace', original => function (workspace, index) {
            const hidden = model._hidden();
            if (!hidden.length)
                return original.call(this, workspace, index);
            if (model.isAgent(workspace))
                return undefined;                       // the agent row is ordered by setRow() only
            const clamped = Math.max(0, Math.min(index, native.count() - hidden.length - 1));
            return original.call(this, workspace, model._toNative(clamped));
        });
        // Not Mutter's own index(): on a workspace Mutter has removed (an overview thumbnail that is still on its way
        // out is sorted with the others) that logs a critical before answering the same -1.
        inj.overrideMethod(WS, 'index', () => function () {
            return model._toPersonal(model._nativeIndex(this));
        });
        inj.overrideMethod(WS, 'set_builtin_struts', original => function (struts) {
            original.call(this, struts);
            if (!model.isAgent(this)) {
                model._struts = struts;                 // what the bar and the dock take from every desktop
                for (const a of model._agents)
                    original.call(a.ws, struts);
            }
        });
        inj.overrideMethod(WS, 'get_neighbor', original => function (direction) {
            const at = model.agentIndex(this);
            if (at >= 0) {                              // Left/Right walk the agent row; there is no way out of it
                let step = 0;
                if (direction === Meta.MotionDirection.LEFT)
                    step = -1;
                else if (direction === Meta.MotionDirection.RIGHT)
                    step = 1;
                if (Clutter.get_default_text_direction() === Clutter.TextDirection.RTL)
                    step = -step;
                return model._agents[Math.max(0, Math.min(at + step, model._agents.length - 1))].ws;
            }
            let n = original.call(this, direction);
            while (model.isAgent(n)) {                  // never from your desktops into the agent row
                const next = original.call(n, direction);
                if (next === n)
                    return this;
                n = next;
            }
            return n;
        });
        inj.overrideMethod(WIN, 'change_workspace_by_index', original => function (index, append) {
            const hidden = model._hidden();
            if (!hidden.length)
                return original.call(this, index, append);
            if (index === -1 && model._agents.length) {
                if (!model.isAgent(this.get_workspace()))
                    this.change_workspace(model.agent);
                return undefined;
            }
            if (index >= 0 && index < native.count() - hidden.length)
                return original.call(this, model._toNative(index), append);
            if (index >= 0 && append) {                 // "a new desktop at the end": a personal one, never an agent's
                const ws = global.workspace_manager.append_new_workspace(false, global.get_current_time());
                this.change_workspace(ws);
            }
            return undefined;
        });

        this._correctCount(personalCount);

        // bookkeeping: where "down" leads, and what had the keyboard there
        this._wmSignals.push(wm.connect('active-workspace-changed', () => this._onActiveChanged()));
        this._wmSignals.push(wm.connect('workspace-removed', () => this._validate()));
        this._displaySignals.push(global.display.connect('notify::focus-window', () => this._onFocusChanged()));
        this._inAgent = false;
        this._onActiveChanged(true);
    }

    uninstall() {
        if (!this._installed)
            return;
        this._installed = false;
        const wm = global.workspace_manager;
        // They must be the last ones when every consumer starts counting them again (see adopt): with a fixed number of
        // workspaces Mutter may have added desktops behind them.
        this._validate();
        this._order();
        const hadAgent = !!this._agents.length;

        for (const id of this._wmSignals)
            wm.disconnect(id);
        this._wmSignals = [];
        for (const id of this._displaySignals)
            global.display.disconnect(id);
        this._displaySignals = [];
        if (this._sweepId)
            GLib.source_remove(this._sweepId);
        if (this._healId)
            GLib.source_remove(this._healId);
        this._sweepId = this._healId = 0;
        for (const a of this._agents)
            this._unwatch(a);

        this._injections.clear();
        const count = this._count;
        this._count = null;
        if (count)
            wm.disconnect(count.id);
        const WM = Meta.WorkspaceManager.prototype;
        for (const [name, descriptor] of this._accessors ?? []) {
            if (descriptor)
                Object.defineProperty(WM, name, descriptor);
            else
                delete WM[name];
        }
        this._accessors = null;

        this._agents = [];
        this._wanted = null;
        this._lost.clear();
        this._pending = -1;
        this._lastPersonal = null;
        this._lastFocus = null;
        this._struts = null;
        this._inAgent = false;
        this._activeAgent = null;
        const here = wm.get_active_workspace();
        if (hadAgent) {
            // Without this module the agent desktops are ordinary last workspaces again: tell every consumer to count again.
            try {
                wm.notify('n-workspaces');
            } catch (e) { /* shutting down */ }
        }
        if (count) {
            count.shared.upper = wm.n_workspaces;
            if (count.dots) {
                delete count.dots._recalculateDots;
                count.dots._recalculateDots();
            }
        }
        // With the overview open, its view follows the count before it has the new desktops and switches to the last one
        // it does have: you stay where you were.
        if (wm.get_active_workspace() !== here)
            here.activate(global.get_current_time());
    }

    // ---- internals ----------------------------------------------------------------------------------------

    /**
     * Mutter writes its own count into the Shell's shared adjustment (a property binding in C, past every override
     * above): the dots in the top bar and the overview's scroll range come from it. It is corrected after every time
     * Mutter says the number changed (this handler runs after that binding, which main.js made long before). The dots
     * also skip the moment in between, or a dot per agent desktop would flash up whenever a desktop comes or goes.
     */
    _correctCount(personalCount) {
        const shared = sharedWorkspacesAdjustment();
        if (!shared)
            return;
        const correct = () => {
            if (shared.upper !== personalCount())
                shared.upper = personalCount();
        };
        const dots = Main.panel.statusArea.activities?.get_children().find(c => c._recalculateDots) ?? null;
        if (dots) {
            const redraw = dots._recalculateDots;
            dots._recalculateDots = function () {
                if (this._workspacesAdjustment.upper === personalCount())
                    redraw.call(this);
            };
        }
        this._count = {shared, dots, id: global.workspace_manager.connect('notify::n-workspaces', correct)};
        correct();
    }

    /** The native indices outside the personal row (the agent desktops and the one being created), ascending. */
    _hidden() {
        const out = [];
        if (!this._agents.length && this._pending < 0)
            return out;
        for (let i = 0, n = this._native.count(); i < n; i++) {
            const ws = this._native.at(i);
            if (i === this._pending || this._agents.some(a => a.ws === ws))
                out.push(i);
        }
        return out;
    }

    _toPersonal(nativeIndex) {
        const hidden = this._hidden();
        if (hidden.includes(nativeIndex))
            return -1;
        return nativeIndex - hidden.filter(i => i < nativeIndex).length;
    }

    /** Mutter's index of a workspace; -1 once Mutter has removed it. */
    _nativeIndex(ws) {
        for (let i = 0, n = this._native.count(); i < n; i++) {
            if (this._native.at(i) === ws)
                return i;
        }
        return -1;
    }

    _toNative(personalIndex, hidden = this._hidden()) {
        let n = personalIndex;
        for (const i of hidden) {
            if (i <= n)
                n++;
        }
        return n;
    }

    /** A desktop for `id`: the one it has, else the placeholder, else a new one at the end of the row. */
    _bind(id) {
        let entry = this._agents.find(a => a.id === id);
        if (entry)
            return entry;
        entry = this._agents.find(a => a.id === null);
        if (!entry)
            return this._append(id);
        entry.id = id;
        return entry;
    }

    /** A new native workspace at the end of the row. Never activates it. */
    _append(id) {
        // The new workspace will be the last native one: from this moment on it is outside the personal row.
        this._pending = this._native.count();
        let ws = null;
        try {
            ws = this._native.append.call(global.workspace_manager, false, global.get_current_time());
        } finally {
            this._pending = -1;
        }
        const entry = {id, ws, gone: false, watch: 0};
        this._agents.push(entry);
        // the same struts as your desktops (see the header); the layout manager refreshes them on every change after this
        if (this._struts)
            this._native.setStruts.call(ws, this._struts);
        Main.layoutManager._queueUpdateRegions?.();
        return entry;
    }

    _remove(entry) {
        this._unwatch(entry);
        // the entry stays in the row while Mutter's own emissions run (the workspace is already out of its list)
        this._removing = true;
        try {
            this._native.remove.call(global.workspace_manager, entry.ws, global.get_current_time());
        } catch (e) {
            console.log(`[agent-workspaces] could not remove an agent desktop: ${e}`);
        } finally {
            this._removing = false;
        }
        this._agents = this._agents.filter(a => a !== entry);
    }

    /** The agent row is the end of Mutter's list, in the order of this._agents. */
    _order() {
        const n = this._native.count();
        const first = n - this._agents.length;
        if (this._agents.every((a, i) => this._native.at(first + i) === a.ws))
            return;
        for (const a of this._agents)
            this._native.reorder.call(global.workspace_manager, a.ws, n - 1);
    }

    _unwatch(entry) {
        if (entry.watch) {
            entry.ws.disconnect(entry.watch);
            entry.watch = 0;
        }
    }

    _sweepSoon(ms) {
        if (this._sweepId)
            return;
        this._sweepId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._sweepId = 0;
            this.sweep();
            return GLib.SOURCE_REMOVE;
        });
    }

    /** Forget desktops that Mutter no longer has (nothing here removed them), and put the row back together. */
    _validate() {
        if (!this._agents.length || this._pending >= 0 || this._removing || !this._native)
            return;
        const present = [];
        for (let i = 0, n = this._native.count(); i < n; i++)
            present.push(this._native.at(i));
        if (this._agents.every(a => present.includes(a.ws)))
            return;
        for (const a of this._agents) {
            if (a.id !== null && !a.gone && !present.includes(a.ws))
                this._lost.add(a.id);
        }
        this._agents = this._agents.filter(a => present.includes(a.ws));
        if (!this._installed)
            return;
        this._healId ||= GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
            this._healId = 0;
            if (this._wanted)
                this.setRow(this._wanted);
            else {
                this.ensureAgent();
                this.emit('agent-changed');
            }
            const lost = [...this._lost];
            this._lost.clear();
            if (lost.length)
                this.emit('desktops-lost', lost);
            return GLib.SOURCE_REMOVE;
        });
    }

    _isPersonalAlive(ws) {
        for (let i = 0, n = this._native.count(); i < n; i++) {
            if (this._native.at(i) === ws)
                return !this.isAgent(ws);
        }
        return false;
    }

    /** Position of the desktop you return to, clamped to the row (0 when the row is empty). */
    _originIndex() {
        const o = this._lastPersonal;
        if (o && this._isPersonalAlive(o))
            return this.personalIndex(o);
        const n = this._native.count() - this._hidden().length;
        return Math.max(0, Math.min(this._lastPersonalIndex ?? 0, n - 1));
    }

    _onActiveChanged(silent = false) {
        const active = global.workspace_manager.get_active_workspace();
        const inAgent = this.isAgent(active);
        if (!inAgent && active) {
            this._lastPersonal = active;
            this._lastPersonalIndex = this.personalIndex(active);
        }
        const current = inAgent ? active : null;
        const switched = current !== this._activeAgent;
        const crossed = inAgent !== this._inAgent;
        this._activeAgent = current;
        this._inAgent = inAgent;
        if (silent)
            return;
        if (crossed)
            this.emit('layer-changed', inAgent);
        if (switched)
            this.emit('agent-changed');
    }

    _onFocusChanged() {
        if (this._inAgent)
            return;
        const w = global.display.focus_window;
        if (w && w.get_window_type() === Meta.WindowType.NORMAL && !this.isAgent(w.get_workspace()))
            this._lastFocus = w;
    }
}
