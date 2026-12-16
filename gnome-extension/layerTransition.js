// The slides of the agent row: up and down between your desktops and the agent row, left and right inside it.
//
// GNOME animates a switch with WorkspaceAnimationController.animateSwitch(from, to, direction, onComplete): the faces of
// the workspaces involved are laid out side by side (MonitorGroup) from the Shell's workspace indices. An agent desktop has
// no such index, and a switch into or out of the agent row must go up or down, so this is a two-face sibling of
// MonitorGroup, built from the same pieces (WorkspaceGroup: the real wallpaper of that face, live clones of its windows,
// windows that are on all workspaces), with the same duration, easing, spacing and input grab.
//
//   entering: your desktop slides down and out, the agent desktop slides down into place from above
//   leaving:  the agent desktop slides up and out, your desktop slides up into place from below
//   between two agent desktops: the same pair of faces side by side, in row order
//
// Left/right between your desktops is untouched: GNOME's own animateSwitch (and Desktop Cube's, when it is on) still runs
// for those. The decision is made where every switch passes, whoever started it: a shortcut, the overview, Alt+Tab, a
// click on the dock icon of an agent app, or Mutter itself.

import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';
import Shell from 'gi://Shell';
import St from 'gi://St';
import Meta from 'gi://Meta';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as Layout from 'resource:///org/gnome/shell/ui/layout.js';
import {WorkspaceGroup, WorkspaceBackground, WORKSPACE_SPACING, WINDOW_ANIMATION_TIME} from 'resource:///org/gnome/shell/ui/workspaceAnimation.js';

const LayerMonitorGroup = GObject.registerClass({
    Properties: {
        // 0: the first face is in view, 1: the second one
        'progress': GObject.ParamSpec.double('progress', null, null, GObject.ParamFlags.READWRITE, 0, 1, 0),
    },
}, class AgentLayerMonitorGroup extends St.Widget {
    /** The second face lies below the first (`horizontal` false) or beside it, on the right in a left-to-right locale. */
    _init(monitor, firstWs, secondWs, horizontal) {
        super._init({
            clip_to_allocation: true,
            style_class: 'workspace-animation',
        });
        this._monitor = monitor;
        this._horizontal = horizontal;
        this._sign = horizontal && Clutter.get_default_text_direction() === Clutter.TextDirection.RTL ? -1 : 1;
        this._progress = 0;
        this.add_constraint(new Layout.MonitorConstraint({index: monitor.index}));

        this._container = new Clutter.Actor();
        this.add_child(this._container);
        // windows that are on all workspaces stay where they are
        this.add_child(new WorkspaceGroup(null, monitor, null));

        this._faces = [new WorkspaceGroup(firstWs, monitor, null), new WorkspaceGroup(secondWs, monitor, null)];
        for (const face of this._faces) {
            this._tolerateNewWindows(face);
            this._container.add_child(face);
        }
        const offset = this._sign * this.distance;
        this._faces[1].set_position(horizontal ? offset : 0, horizontal ? 0 : offset);
    }

    get index() {
        return this._monitor.index;
    }

    /**
     * A WorkspaceGroup restacks its clones whenever the display restacks, and assumes every window that should be on its face
     * was there when it was built. A window that maps during the slide (an agent app that has just started) has
     * no clone on it yet, and GNOME's own code then throws. It appears for real when the slide ends, so a face just skips that
     * restack. (The same error happens in GNOME's own switch if a window is moved onto the workspace being switched to.)
     */
    _tolerateNewWindows(face) {
        const restack = face._syncStacking;
        face._syncStacking = function () {
            try {
                restack.call(this);
            } catch (e) {
                if (!(e instanceof TypeError))
                    throw e;
            }
        };
    }

    /**
     * GNOME's theme paints the space between two faces (`.workspace-animation`), and extensions that blur or replace it
     * (Blur my Shell) do it through hooks of the horizontal switch that a vertical one does not go through. When the
     * theme leaves it transparent, the real windows at their resting places would show through, so the real wallpaper
     * goes behind the faces.
     */
    ensureOpaqueGap() {
        if (this._backdrop || this.get_theme_node().get_background_color().alpha === 255)
            return;
        this._backdrop = new WorkspaceBackground(null, this._monitor);
        this.insert_child_below(this._backdrop, this._container);
    }

    /**
     * Put a picture of the top bar on one of the two faces, so it travels with that desktop. Used when the bar is on
     * one side only (a fullscreen window has none): GNOME shows or hides the real one the instant the switch starts.
     */
    carryPanel(faceIndex) {
        const panel = Main.layoutManager.panelBox;
        const clone = new Clutter.Clone({source: panel, reactive: false});
        clone.set_position(panel.x - this._monitor.x, panel.y - this._monitor.y);
        clone.set_size(panel.width, panel.height);
        this._faces[faceIndex].add_child(clone);
    }

    get distance() {
        return (this._horizontal ? this._monitor.width : this._monitor.height) +
            WORKSPACE_SPACING * St.ThemeContext.get_for_stage(global.stage).scale_factor;
    }

    get progress() {
        return this._progress;
    }

    set progress(p) {
        this._progress = p;
        const offset = -Math.round(p * this.distance) * this._sign;
        if (this._horizontal)
            this._container.x = offset;
        else
            this._container.y = offset;
        this.notify('progress');
    }
});

export class LayerTransition {
    constructor(model) {
        this._model = model;
        this._data = null;
        this.lastSamples = [];      // container offsets of the last slide, one per frame (test hook)
        this.lastAxis = null;       // 'x' or 'y': the direction of the last slide (test hook)
    }

    get running() {
        return !!this._data;
    }

    /**
     * Slide from one workspace to another, at least one of them an agent desktop. onComplete is what the Shell wants called
     * when the switch is over (completed_switch_workspace); it is not called when the animation is cancelled by the
     * compositor.
     */
    play(fromWs, toWs, onComplete) {
        this.cancel();
        const fromAt = this._model.agentIndex(fromWs);
        const toAt = this._model.agentIndex(toWs);
        const horizontal = fromAt >= 0 && toAt >= 0;
        // the first face is the left one, or the upper one: the agent desktop
        const forward = horizontal ? fromAt < toAt : toAt < 0;
        const [firstWs, secondWs] = forward ? [fromWs, toWs] : [toWs, fromWs];
        const start = forward ? 0 : 1;

        const controller = Main.wm._workspaceAnimation;
        if (controller?._swipeTracker)
            controller._swipeTracker.enabled = false;

        const onlyPrimary = Meta.prefs_get_workspaces_only_on_primary();
        const groups = [];
        let panelCarried = false;
        for (const monitor of Main.layoutManager.monitors) {
            if (onlyPrimary && monitor.index !== Main.layoutManager.primaryIndex)
                continue;
            const group = new LayerMonitorGroup(monitor, firstWs, secondWs, horizontal);
            Main.uiGroup.insert_child_above(group, global.window_group);
            group.ensureOpaqueGap();
            if (monitor.index === Main.layoutManager.primaryIndex) {
                const firstHasBar = !this._hidesPanel(firstWs, monitor.index);
                const secondHasBar = !this._hidesPanel(secondWs, monitor.index);
                if (firstHasBar !== secondHasBar) {
                    group.carryPanel(firstHasBar ? 0 : 1);
                    panelCarried = true;
                }
            }
            groups.push(group);
        }

        global.compositor.disable_unredirect();
        let grab = null;
        try {
            grab = Main.pushModal(global.stage, {actionMode: Shell.ActionMode.NORMAL});
        } catch (e) {
            grab = null;
        }

        if (panelCarried)
            Main.layoutManager.panelBox.opacity = 0;     // the picture of it is travelling
        const data = this._data = {groups, grab, onComplete, controller, panelCarried};
        const primary = groups.find(g => g.index === Main.layoutManager.primaryIndex);
        this.lastSamples = [];
        this.lastAxis = horizontal ? 'x' : 'y';
        primary?.connect('notify::progress', () => this.lastSamples.push(Math.round(-primary.progress * primary.distance)));
        const params = {duration: WINDOW_ANIMATION_TIME, mode: Clutter.AnimationMode.EASE_OUT_CUBIC};
        for (const group of groups) {
            group.progress = start;
            const done = group.index === Main.layoutManager.primaryIndex ? () => this._finish(data, true) : null;
            group.ease_property('progress', 1 - start, done ? {...params, onComplete: done} : params);
        }
        if (!groups.some(g => g.index === Main.layoutManager.primaryIndex))
            this._finish(data, true);
    }

    /** Whether a fullscreen window on this monitor, on that workspace, makes GNOME hide the top bar. */
    _hidesPanel(ws, monitorIndex) {
        return !!ws?.list_windows().some(w => w.is_fullscreen() && !w.minimized && w.get_monitor() === monitorIndex);
    }

    /** Stop at once (the compositor killed the switch, the screen locked, the extension is going away). */
    cancel() {
        if (this._data)
            this._finish(this._data, false);
    }

    _finish(data, complete) {
        if (this._data !== data)
            return;
        this._data = null;
        global.compositor.enable_unredirect();
        if (data.grab)
            Main.popModal(data.grab);
        for (const group of data.groups) {
            group.remove_all_transitions();
            group.destroy();
        }
        if (data.panelCarried)
            Main.layoutManager.panelBox.opacity = 255;
        // GNOME's swipe between desktops stays off while you are in the agent row (see extension.js)
        if (data.controller?._swipeTracker)
            data.controller._swipeTracker.enabled = !this._model.agentActive;
        if (complete)
            data.onComplete();
    }
}
