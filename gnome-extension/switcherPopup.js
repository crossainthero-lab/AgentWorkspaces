// The workspace switcher popup (the pill of dots GNOME shows for a moment when you switch desktops with the keyboard).
//
// The dots are drawn by GNOME from the workspace count, which the workspace model already limits to your desktops, so the
// row is exactly the row of dots GNOME always draws, with the same spacing and animation. The agent desktops are not dots
// in that row: they are diamonds, one each and in their order, in a pill of their own centred above the row. While you
// are up there the diamond of the desktop you are on is lit (then none of the dots is). With no agent desktop the popup
// is GNOME's, untouched.

import St from 'gi://St';

import {InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';
import {MonitorWorkspaceSwitcherPopup} from 'resource:///org/gnome/shell/ui/workspaceSwitcherPopup.js';

const GAP = 6; // between the agent pill and the row of dots, logical pixels

export class SwitcherIndicator {
    constructor(model) {
        this._model = model;
        this._injections = new InjectionManager();
        this._popups = new Set();
    }

    enable() {
        const model = this._model;
        const self = this;
        this._injections.overrideMethod(MonitorWorkspaceSwitcherPopup.prototype, 'redisplay', original =>
            function (activeWorkspaceIndex) {
                // GNOME draws the row of dots (the active one lit, none when the index is -1 = the agent layer)
                original.call(this, activeWorkspaceIndex);
                const row = model.agents;
                const lit = activeWorkspaceIndex === -1 ? row.indexOf(global.workspace_manager.get_active_workspace()) : -1;
                self._sync(this, row.length, lit);
            });
    }

    disable() {
        this._injections.clear();
        for (const popup of [...this._popups])
            this._remove(popup);
        this._popups.clear();
    }

    _sync(popup, count, lit) {
        if (!count) {
            this._remove(popup);
            return;
        }
        if (!popup._agentPill) {
            const pill = new St.BoxLayout({style_class: 'workspace-switcher agent-workspace-switcher'});
            popup.add_child(pill);
            popup._agentPill = pill;
            const place = () => this._place(popup);
            popup._list.connectObject('notify::allocation', place, pill);
            pill.connect('notify::allocation', place);
            this._popups.add(popup);
            popup.connect('destroy', () => this._popups.delete(popup));
        }
        const pill = popup._agentPill;
        while (pill.get_n_children() > count)
            pill.get_last_child().destroy();
        while (pill.get_n_children() < count) {
            const diamond = new St.Bin({style_class: 'ws-switcher-indicator agent-ws-switcher-indicator'});
            diamond.set_pivot_point(0.5, 0.5);
            diamond.rotation_angle_z = 45;
            pill.add_child(diamond);
        }
        pill.get_children().forEach((diamond, i) => {
            if (i === lit)
                diamond.add_style_pseudo_class('active');
            else
                diamond.remove_style_pseudo_class('active');
        });
        this._place(popup);
    }

    /**
     * Centred above the row of dots, from their real allocation: the row is rebuilt on every redisplay and only has its
     * theme padding once it has been laid out, so this runs again whenever the row or the pill is allocated.
     */
    _place(popup) {
        const pill = popup._agentPill;
        const list = popup._list;
        if (!pill || !list || !list.width || !pill.width)
            return;
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        const x = Math.round(list.x + (list.width - pill.width) / 2);
        const y = Math.round(list.y - pill.height - GAP * scale);
        if (pill.x !== x || pill.y !== y)
            pill.set_position(x, y);
    }

    _remove(popup) {
        if (!popup._agentPill)
            return;
        popup._agentPill.destroy();
        popup._agentPill = null;
        this._popups.delete(popup);
    }
}
