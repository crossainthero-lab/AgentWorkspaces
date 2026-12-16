// The agent row in the Activities overview (Super).
//
// GNOME draws one row of workspace thumbnails per monitor that has workspaces (the primary one, and with "workspaces on
// all displays" every other one too); the workspace model limits each row to your desktops, with GNOME's own ordering,
// spacing, animation and selection ring. The agent desktops are not in that row. They are a row of their own ABOVE it,
// centred, one thumbnail each in their order, the same size as the others (smaller only if they would not fit the
// monitor), drawn by GNOME's own WorkspaceThumbnail (live: what that agent desktop shows on that monitor) inside a
// container that carries GNOME's `workspace-thumbnails` class so the theme styles it like the real ones. The ring that
// marks the current desktop is GNOME's own style class too: it is on the thumbnail of the agent desktop you are on while
// you are up in the agent row, and then not on any of your desktops, on any monitor.
//
// With a single desktop GNOME shows no row of thumbnails at all; the agent row is then the only one, right below the
// search entry, so the layer stays visible (and clickable) for the most common setup.
//
// Room for the extra row is taken from the big workspace view below, in proportion to how far the overview has opened
// (so the open/close zoom of the windows stays exact), by shifting the allocation of two actors in the overview's own
// layout: the thumbnail row and the workspace view (on a secondary monitor, the same two actors of GNOME's
// SecondaryMonitorDisplay). Nothing is drawn while there is no agent desktop.
//
// Clicking an agent thumbnail goes to that desktop (the overview closes first, then the slide plays); clicking the one
// you are on just closes the overview. An agent window dragged out of one onto one of your desktops moves there; nothing
// can be dropped onto the agent row.

import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {ControlsState} from 'resource:///org/gnome/shell/ui/overviewControls.js';
import {WorkspaceThumbnail} from 'resource:///org/gnome/shell/ui/workspaceThumbnail.js';
import {SecondaryMonitorDisplay} from 'resource:///org/gnome/shell/ui/workspacesView.js';

const THUMBNAIL_NORMAL = 4;     // workspaceThumbnail.js, ThumbnailState: above this a thumbnail is on its way out

const AgentThumbnailSlot = GObject.registerClass(
class AgentThumbnailSlot extends St.Widget {
    _init(thumbnail, indicator) {
        super._init({
            style_class: 'workspace-thumbnails agent-thumbnail-slot',
            reactive: true,
        });
        this.thumbnail = thumbnail;
        this.indicator = indicator;
        this.add_child(thumbnail);
        this.add_child(indicator);
        this.hscale = 1;
        this.vscale = 1;
        this.portholeKey = '';
        this.bindings = [];
    }

    vfunc_allocate(box) {
        this.set_allocation(box);
        const width = box.get_width();
        const height = box.get_height();
        const child = new Clutter.ActorBox();
        child.init_rect(0, 0, width, height);
        this.thumbnail.setScale(this.hscale, this.vscale);
        this.thumbnail.allocate(child);

        // the ring sits just outside the thumbnail, like the row's own
        const node = this.indicator.get_theme_node();
        const left = node.get_padding(St.Side.LEFT) + node.get_border_width(St.Side.LEFT);
        const right = node.get_padding(St.Side.RIGHT) + node.get_border_width(St.Side.RIGHT);
        const top = node.get_padding(St.Side.TOP) + node.get_border_width(St.Side.TOP);
        const bottom = node.get_padding(St.Side.BOTTOM) + node.get_border_width(St.Side.BOTTOM);
        const ring = new Clutter.ActorBox();
        ring.init_rect(-left, -top, width + left + right, height + top + bottom);
        this.indicator.allocate(ring);
    }
});

/**
 * One monitor's row of desktop thumbnails and the agent row above it.
 *
 * `box` is GNOME's ThumbnailsBox (the row), `view` the workspace view allocated after it, `container` their parent (the
 * agent thumbnails are added there), `adjustment` the overview's state adjustment. GNOME's layout code allocates `box` and
 * then `view` from JavaScript, every time; both calls are wrapped (instance entries that shadow the prototype's method).
 */
class Strip {
    constructor(layer, {container, box, view, adjustment, relayout}) {
        this._layer = layer;
        this.container = container;
        this.box = box;
        this.view = view;
        this._adjustment = adjustment;
        this.relayout = relayout;
        this.slots = [];            // one AgentThumbnailSlot per agent desktop, in row order
        this._rowShift = 0;
        this._rowTop = 0;
        this._hooked = false;
    }

    hook() {
        const strip = this;
        const {box, view} = this;
        const origBox = box.allocate;
        const origView = view.allocate;
        box.allocate = function (b) {
            origBox.call(this, strip._shiftRow(b));
        };
        view.allocate = function (b) {
            origView.call(this, strip._placeAndShrink(b));
        };
        this._hooked = true;
    }

    unhook() {
        if (!this._hooked)
            return;
        // the instance entries shadow the prototype's method: dropping them restores it
        delete this.box.allocate;
        delete this.view.allocate;
        this._hooked = false;
    }

    /** One thumbnail per agent desktop of `workspaces`, in that order; the ones already there are kept. */
    setDesktops(workspaces) {
        const old = this.slots;
        this.slots = workspaces.map(ws => old.find(s => s.workspace === ws) ?? this._createSlot(ws));
        for (const slot of old) {
            if (!this.slots.includes(slot))
                this._destroySlot(slot);
        }
        // the desktops' ring is theirs again
        if (!this.slots.length && this.box?._indicator)
            this.box._indicator.visible = true;
    }

    _createSlot(workspace) {
        const box = this.box;
        const thumbnail = new WorkspaceThumbnail(workspace, box._monitorIndex);
        // The agent's windows are live in it, as in any desktop thumbnail. A click anywhere (a window included) goes there;
        // dragging one of its windows onto one of your desktops moves that window down there (GNOME's own drag and drop,
        // the explicit way to take a window out of the agent workspace). Nothing can be dropped onto it.
        thumbnail.activate = () => this._layer._activate(workspace);
        const indicator = new St.Bin({style_class: 'workspace-thumbnail-indicator'});
        Shell.util_set_hidden_from_pick(indicator, true);
        indicator.hide();
        const slot = new AgentThumbnailSlot(thumbnail, indicator);
        slot.workspace = workspace;

        const click = new Clutter.ClickGesture();
        click.connect('recognize', () => this._layer._activate(workspace));
        slot.add_action(click);

        // follow the thumbnail row's own fade in and out
        slot.bindings = ['opacity', 'translation_y'].map(p =>
            box.bind_property(p, slot, p, GObject.BindingFlags.SYNC_CREATE));
        slot.connectObject('notify::opacity', () => {
            slot.reactive = slot.opacity > 0;       // faded out (the app grid): nothing to click
        }, this);
        this.container.add_child(slot);
        return slot;
    }

    _destroySlot(slot) {
        for (const b of slot.bindings)
            b.unbind();
        slot.destroy();
    }

    /** The ring is on the thumbnail of the agent desktop you are on (`current`), and then on none of your desktops. */
    syncActive(current) {
        let here = false;
        for (const slot of this.slots) {
            slot.indicator.visible = slot.workspace === current;
            here ||= slot.indicator.visible;
        }
        if (this.box?._indicator)
            this.box._indicator.visible = !here;
        this.box?.queue_relayout();
    }

    /**
     * Size of one agent thumbnail: exactly that of GNOME's own (the row's scale once it has one; before that, and when the
     * row is not shown, the scale the row would take, by the same arithmetic as ThumbnailsBox.vfunc_allocate), made
     * smaller only when the agent row would not fit in `width`.
     */
    _metrics(width) {
        const box = this.box;
        const porthole = box._porthole;
        let scale = box._scale;
        if (!(scale > 0)) {
            const node = box.get_theme_node();
            const [, natural] = box.get_preferred_height(width);
            const available = Math.min(natural, porthole.height * box.maxThumbnailScale) - node.get_vertical_padding() -
                node.get_border_width(St.Side.TOP) - node.get_border_width(St.Side.BOTTOM);
            scale = Math.min(available / porthole.height, box.maxThumbnailScale);
        }
        const node = box.get_theme_node();
        const spacing = node.get_length('spacing');
        let height = Math.round(porthole.height * scale);
        let thumbWidth = Math.round(height * porthole.width / porthole.height);
        const n = this.slots.length;
        const available = node.adjust_for_width(width) - (n - 1) * spacing;
        if (n * thumbWidth > available) {
            thumbWidth = Math.floor(available / n);
            height = Math.round(thumbWidth * porthole.height / porthole.width);
        }
        const expand = box.visible ? box.expandFraction : 1;
        return {
            porthole, spacing,
            // the gap is twice the one between two desktops: this is another layer, not a neighbour, and the ring needs room
            gap: spacing * 2,
            width: thumbWidth,
            height: height * expand,
            padding: node.get_padding(St.Side.TOP) + node.get_border_width(St.Side.TOP),
        };
    }

    /** The thumbnail row (when shown) is allocated lower by the agent row. */
    _shiftRow(allocation) {
        this._rowShift = 0;
        if (!this.slots.length || !this.box.visible || !this.box._porthole)
            return allocation;
        const m = this._metrics(allocation.get_width());
        this._rowShift = m.height + m.gap;
        this._rowTop = allocation.y1 + m.padding;
        const moved = allocation.copy();
        moved.y1 += this._rowShift;
        moved.y2 += this._rowShift;
        return moved;
    }

    /** The big view places the agent row and gives up the same height, in proportion to how open the overview is. */
    _placeAndShrink(allocation) {
        if (!this.slots.length || !this.box._porthole)
            return allocation;
        const m = this._metrics(allocation.get_width());
        let top = this._rowTop;
        let shift = this._rowShift;
        if (!this.box.visible || !shift) {
            // no row of desktops: the agent row takes the place right below the search entry
            top = allocation.y1 + m.padding;
            shift = m.height + m.gap;
        }
        this._rowShift = 0;

        const {porthole} = m;
        const key = `${porthole.x},${porthole.y},${porthole.width},${porthole.height}`;
        const n = this.slots.length;
        const rtl = Clutter.get_default_text_direction() === Clutter.TextDirection.RTL;
        const left = allocation.x1 + (allocation.get_width() - n * m.width - (n - 1) * m.spacing) / 2;
        this.slots.forEach((slot, i) => {
            if (slot.portholeKey !== key) {
                slot.thumbnail.setPorthole(porthole.x, porthole.y, porthole.width, porthole.height);
                slot.portholeKey = key;
            }
            slot.hscale = m.width / porthole.width;
            slot.vscale = m.height / porthole.height;
            const slotBox = new Clutter.ActorBox();
            slotBox.init_rect(Math.round(left + (rtl ? n - 1 - i : i) * (m.width + m.spacing)), Math.round(top), m.width, m.height);
            slot.allocate(slotBox);
        });

        const params = this._adjustment.getStateTransitionParams();
        const weight = st => (st === ControlsState.WINDOW_PICKER ? 1 : 0);
        const w = params.transitioning
            ? weight(params.initialState) + (weight(params.finalState) - weight(params.initialState)) * params.progress
            : weight(params.currentState);
        if (w <= 0)
            return allocation;
        const shrunk = allocation.copy();
        shrunk.y1 += Math.round(shift * w);
        return shrunk;
    }
}

export class OverviewLayer {
    /** @param {object} ext the extension: .model, .enterFromOverview(workspace) */
    constructor(ext) {
        this._ext = ext;
        this._model = ext.model;
        this._primary = null;
        this._secondary = new Map();     // SecondaryMonitorDisplay -> Strip, while the overview shows them
        this._display = null;

        this._overviewIds = [
            Main.overview.connect('showing', () => this._sync()),
            Main.overview.connect('hidden', () => this._sync()),
        ];
        this._modelIds = [
            this._model.connect('agent-changed', () => this._sync()),
            this._model.connect('layer-changed', () => this._syncActive()),
        ];
        this._hook();
        this._sync();
    }

    // the primary monitor's agent thumbnails and the secondary monitors' strips (tests)
    get slots() {
        return this._primary?.slots ?? [];
    }

    get secondaryStrips() {
        return [...this._secondary.values()];
    }

    destroy() {
        for (const id of this._overviewIds)
            Main.overview.disconnect(id);
        for (const id of this._modelIds)
            this._model.disconnect(id);
        this._overviewIds = [];
        this._modelIds = [];
        this._dropSecondaries();
        if (this._primary) {
            this._primary.unhook();
            this._primary.setDesktops([]);
            this._primary = null;
        }
        if (this._display) {
            delete this._display._updateWorkspacesViews;
            this._display = null;
        }
        this._ext = null;
        this._model = null;
    }

    _controls() {
        return Main.overview._overview?.controls ?? null;
    }

    /** The agent desktops to draw now. */
    _desktops() {
        return Main.overview.visible && !Main.layoutManager._startingUp ? this._model.agents : [];
    }

    _hook() {
        const controls = this._controls();
        const box = controls?._thumbnailsBox;
        const view = controls?._workspacesDisplay;
        if (!box || !view)
            return;
        this._primary = new Strip(this, {
            container: controls, box, view, adjustment: controls._stateAdjustment,
            relayout: () => controls.layout_manager.layout_changed(),
        });
        this._primary.hook();
        // GNOME builds the secondary monitors' displays when the overview opens and when monitors change, and destroys
        // them when it closes: their agent thumbnails follow
        const layer = this;
        const orig = view._updateWorkspacesViews;
        view._updateWorkspacesViews = function (...args) {
            const r = orig.apply(this, args);
            layer._syncSecondaries();
            return r;
        };
        this._display = view;
    }

    _sync() {
        const p = this._primary;
        if (!p)
            return;
        this._repairRows();
        p.setDesktops(this._desktops());
        this._syncSecondaries();
        this._syncActive();
        p.relayout();
    }

    // GNOME takes thumbnails off a row by position, counting those still on their way out, and those sort first when
    // workspaces are reordered: with one around, hiding the agent desktops takes YOURS off a row that is on screen (seen
    // when the extension is enabled again while the overview is open). Such a row is built again, as on opening.
    _repairRows() {
        if (!Main.overview.visible)
            return;
        const mine = this._model.personalWorkspaces();
        const views = this._display?._workspacesViews ?? [];
        for (const row of [this._primary.box, ...views.map(v => v._thumbnails)]) {
            if (!row?._thumbnails?.length)
                continue;
            const shown = row._thumbnails.filter(t => t.state <= THUMBNAIL_NORMAL);
            if (shown.length !== mine.length || shown.some((t, i) => t.metaWorkspace !== mine[i])) {
                const {_scale, _targetScale} = row;
                row._destroyThumbnails();
                row._createThumbnails();
                // at the size it had: a row built mid-change would be measured too small and stay so
                if (_scale > 0)
                    Object.assign(row, {_scale, _targetScale});
            }
        }
    }

    _syncSecondaries() {
        const desktops = this._desktops();
        const displays = desktops.length && !Meta.prefs_get_workspaces_only_on_primary()
            ? (this._display?._workspacesViews ?? []).filter(v => v instanceof SecondaryMonitorDisplay)
            : [];
        for (const [d, strip] of this._secondary) {
            if (!displays.includes(d) || strip.view !== d._workspacesView) {
                strip.unhook();
                strip.setDesktops([]);
                d.disconnectObject(this);
                this._secondary.delete(d);
            }
        }
        for (const d of displays) {
            if (!d._thumbnails || !d._workspacesView)
                continue;
            let strip = this._secondary.get(d);
            if (!strip) {
                strip = new Strip(this, {
                    container: d, box: d._thumbnails, view: d._workspacesView, adjustment: d._overviewAdjustment,
                    relayout: () => d.queue_relayout(),
                });
                strip.hook();
                // closing the overview destroys the display, and with it the thumbnails and both hooked actors
                d.connectObject('destroy', () => this._secondary.delete(d), this);
                this._secondary.set(d, strip);
            }
            strip.setDesktops(desktops);
            strip.syncActive(this._current());
            strip.relayout();
        }
    }

    _dropSecondaries() {
        for (const [d, strip] of this._secondary) {
            strip.unhook();
            strip.setDesktops([]);
            d.disconnectObject(this);
        }
        this._secondary.clear();
    }

    /** The agent desktop you are on, or null. */
    _current() {
        return this._model.agentActive ? global.workspace_manager.get_active_workspace() : null;
    }

    _syncActive() {
        const current = this._current();
        this._primary?.syncActive(current);
        for (const strip of this._secondary.values())
            strip.syncActive(current);
    }

    _activate(workspace) {
        if (global.workspace_manager.get_active_workspace() === workspace)
            Main.overview.hide();
        else
            this._ext.enterFromOverview(workspace);
    }
}
