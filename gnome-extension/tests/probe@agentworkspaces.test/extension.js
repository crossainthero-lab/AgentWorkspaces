// TEST-ONLY probe, loaded into an ISOLATED headless GNOME Shell (never install it on a real desktop).
// Exposes dev.agentworkspaces.Probe on the private session bus: Eval (run JS inside the shell, returns JSON),
// Shot (Shell.Screenshot of the whole stage), Press (a key chord) and Click through the shell's own virtual devices.
// Same idea as the probe of the sibling Gnotch test harness.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

Gio._promisify(Shell.Screenshot.prototype, 'screenshot', 'screenshot_finish');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

const XML = `<node><interface name="dev.agentworkspaces.Probe">
  <method name="Shot"><arg type="s" direction="in"/><arg type="b" direction="out"/></method>
  <method name="Eval"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
  <method name="Press"><arg type="as" direction="in"/></method>
  <method name="Click"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="in"/></method>
</interface></node>`;

const sleep = ms => new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => (resolve(), GLib.SOURCE_REMOVE)));

// One keyboard and one pointer for the whole shell (also used by the harness' Eval snippets): a device that has just been
// created loses its first events.
function devices() {
    const seat = Clutter.get_default_backend().get_default_seat();
    return globalThis.__aw ??= {
        ptr: seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE),
        kbd: seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE),
    };
}

export default class Probe extends Extension {
    enable() {
        this._impl = Gio.DBusExportedObject.wrapJSObject(XML, this);
        this._impl.export(Gio.DBus.session, '/dev/agentworkspaces/Probe');
        this._own = Gio.DBus.session.own_name('dev.agentworkspaces.Probe', Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        this._impl?.unexport();
        Gio.bus_unown_name(this._own);
    }

    async Shot(path) {
        const stream = Gio.File.new_for_path(path).replace(null, false, Gio.FileCreateFlags.NONE, null);
        const shot = new Shell.Screenshot();
        await shot.screenshot(false, stream);
        stream.close(null);
        return true;
    }

    /** Real key events through Mutter's input pipeline: pressed in order (the last one is the key), released in reverse. */
    async Press(names) {
        const {kbd} = devices();
        const codes = names.map(n => Clutter[`KEY_${n}`]);
        for (const c of codes)
            kbd.notify_keyval(GLib.get_monotonic_time(), c, Clutter.KeyState.PRESSED);
        await sleep(80);
        for (const c of codes.reverse())
            kbd.notify_keyval(GLib.get_monotonic_time(), c, Clutter.KeyState.RELEASED);
    }

    async Click(x, y, button) {
        const {ptr} = devices();
        ptr.notify_absolute_motion(GLib.get_monotonic_time(), x, y);
        await sleep(50);
        ptr.notify_button(GLib.get_monotonic_time(), button, Clutter.ButtonState.PRESSED);
        await sleep(60);
        ptr.notify_button(GLib.get_monotonic_time(), button, Clutter.ButtonState.RELEASED);
    }

    async Eval(code) {
        try {
            const fn = new AsyncFunction('Main', 'Gio', 'GLib', 'St', 'Clutter', 'Meta', 'Shell', 'global', code);
            const r = await fn(Main, Gio, GLib, St, Clutter, Meta, Shell, global);
            return JSON.stringify(r === undefined ? null : r);
        } catch (e) {
            return JSON.stringify({error: `${e}`, stack: `${e.stack}`});
        }
    }
}
