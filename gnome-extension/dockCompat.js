// The dock (Ubuntu Dock / Dash to Dock) on an agent desktop.
//
// Its intellihide decides which windows the dock gets out of the way of by comparing each window's workspace index with
// get_active_workspace_index(). While you are up in the agent layer the workspace model answers that question with the
// desktop you came from (so GNOME keeps it, and the overview and the switcher stay on it), so the dock would dodge your
// hidden desktop's windows and ignore the agent's, which are the ones on screen. Up there, this makes the dock look at the
// agent workspace, exactly as it looks at a desktop. Nothing changes on your desktops.

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';

const DOCKS = ['ubuntu-dock@ubuntu.com', 'dash-to-dock@micxgx.gmail.com'];

export class DockCompat {
    constructor(model) {
        this._model = model;
        this._injections = new InjectionManager();
        this._patched = new Set();
        this._destroyed = false;
    }

    enable() {
        this._patchAll().catch(e => console.log(`[agent-workspaces] dock: ${e}`));
        // a dock enabled after this extension (the order in enabled-extensions)
        Main.extensionManager.connectObject('extension-state-changed', (_m, ext) => {
            if (DOCKS.includes(ext?.uuid))
                this._patchAll().catch(e => console.log(`[agent-workspaces] dock: ${e}`));
        }, this);
    }

    disable() {
        this._destroyed = true;
        Main.extensionManager.disconnectObject(this);
        this._injections.clear();
        this._patched.clear();
    }

    async _patchAll() {
        for (const uuid of DOCKS) {
            const ext = Main.extensionManager.lookup(uuid);
            const file = ext?.dir?.get_child('intellihide.js');
            if (!file || this._patched.has(file.get_uri()) || !file.query_exists(null))
                continue;
            // The same URL the dock imported it from: the same module, the same class.
            const mod = await import(file.get_uri());
            if (this._destroyed)
                return;
            const proto = mod?.Intellihide?.prototype;
            if (!proto || typeof proto._intellihideFilterInteresting !== 'function' || this._patched.has(file.get_uri()))
                continue;
            this._patched.add(file.get_uri());
            const model = this._model;
            this._injections.overrideMethod(proto, '_intellihideFilterInteresting', original => function (wa) {
                if (!model.agentActive)
                    return original.call(this, wa);
                const w = wa?.get_meta_window?.();
                if (!w || (w.get_workspace() !== model.agent && !w.is_on_all_workspaces()))
                    return false;
                return model.asIfAgentCurrent(() => original.call(this, wa));
            });
        }
    }
}
