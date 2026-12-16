"""UNIT tests (no compositor): the Wayland relay of native workspaces (aw/wlproxy.py).

The relay sits between an agent's app and GNOME Shell. These tests drive it with hand-made wire messages over socket
pairs and check what reaches each side: the wire format round-trips, requests that carry the agent's synthetic serials
never reach Mutter where they would act on your seat, selections the app claims during agent input stay with the app
(not cancelled), activation requests need recent human input, and a destroyed surface is never named again.

Host boundary: an app can bind only what it was offered and cannot desynchronise the relay's object table.
"""
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from aw import wlproxy  # noqa: E402
from aw.wlproxy import decode, encode  # noqa: E402

REG = wlproxy.load_registry()


def req(iface, name):
    return REG[iface].req_by_name[name]


def ev(iface, name):
    return REG[iface].ev_by_name[name]


class Rig:
    """A relay between two socket pairs: `app` is what the app would write/read, `shell` what GNOME Shell would."""

    def __init__(self, **relay_options):
        self.app, c = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.shell, s = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.app.setblocking(False)
        self.shell.setblocking(False)
        self.relay = wlproxy.Relay(c, s, **relay_options)

    def obj(self, oid, iface, ver=None):
        self.relay.objs[oid] = (REG[iface], ver or REG[iface].version)

    def send(self, oid, spec, args, fds=()):
        if spec.name == "bind":                       # untyped new_id: (interface, version, id), which encode() leaves out
            name, ver, new = args[1]
            b = name.encode() + b"\0"
            body = struct.pack("<II", args[0], len(b)) + b + b"\0" * (-len(b) % 4) + struct.pack("<II", ver, new)
            data = struct.pack("<II", oid, ((8 + len(body)) << 16) | spec.opcode) + body
        else:
            data = encode(oid, spec.opcode, spec, args)
        if fds:
            socket.send_fds(self.app, [data], list(fds))
        else:
            self.app.send(data)
        self.relay.c.read()
        self.relay.pump(self.relay.c)
        self.relay.s.flush()
        self.relay.c.flush()

    def event(self, oid, spec, args):
        self.shell.send(encode(oid, spec.opcode, spec, args))
        self.relay.s.read()
        self.relay.pump(self.relay.s)
        self.relay.c.flush()

    @staticmethod
    def _drain(sock):
        out = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except BlockingIOError:
                return out
            if not chunk:
                return out
            out += chunk

    @staticmethod
    def _split(buf):
        msgs = []
        while len(buf) >= 8:
            obj, opsize = struct.unpack_from("<II", buf)
            size = opsize >> 16
            msgs.append((obj, opsize & 0xFFFF, buf[:size]))
            buf = buf[size:]
        return msgs

    def to_shell(self):
        return self._split(self._drain(self.shell))

    def to_app(self):
        return self._split(self._drain(self.app))

    def close(self):
        for s in (self.app, self.shell):
            s.close()
        self.relay.c.close()
        self.relay.s.close()


class WireFormat(unittest.TestCase):
    def test_round_trip(self):
        spec = req("xdg_toplevel", "set_title")
        data = encode(7, spec.opcode, spec, ["Grüße, agent"])
        self.assertEqual(decode(spec, data, []), ["Grüße, agent".encode()])   # strings pass through as bytes, untouched
        spec = req("wl_surface", "damage_buffer")
        self.assertEqual(decode(spec, encode(3, spec.opcode, spec, [1, 2, 300, 400]), []), [1, 2, 300, 400])

    def test_registry_knows_what_gnome_offers(self):
        for name in ("wl_display", "xdg_wm_base", "zwp_linux_dmabuf_v1", "zwp_primary_selection_device_v1",
                     "xdg_activation_v1", "gtk_shell1", "zwp_text_input_v3", "wp_viewporter"):
            self.assertIn(name, REG, name)


class SyntheticSerials(unittest.TestCase):
    def setUp(self):
        self.r = Rig()
        self.serial = self.r.relay.next_serial()      # a serial only the agent's input ever used

    def tearDown(self):
        self.r.close()

    def test_selection_claimed_during_agent_input_stays_with_the_app(self):
        r = self.r
        r.obj(10, "wl_data_device")
        r.obj(11, "wl_data_source")
        r.send(10, req("wl_data_device", "set_selection"), [11, self.serial])
        self.assertEqual(r.to_shell(), [], "the claim must not reach Mutter (your clipboard)")
        self.assertEqual(r.to_app(), [], "the app keeps its selection: no 'cancelled'")

    def test_primary_selection_too(self):
        r = self.r
        r.obj(20, "zwp_primary_selection_device_v1")
        r.obj(21, "zwp_primary_selection_source_v1")
        r.send(20, req("zwp_primary_selection_device_v1", "set_selection"), [21, self.serial])
        self.assertEqual(r.to_shell(), [])
        self.assertEqual(r.to_app(), [])

    def test_selection_with_a_real_serial_passes(self):
        r = self.r
        r.obj(10, "wl_data_device")
        r.obj(11, "wl_data_source")
        r.relay.max_serial = 5000
        r.send(10, req("wl_data_device", "set_selection"), [11, 4999])
        self.assertEqual(len(r.to_shell()), 1)

    def test_drag_during_agent_input_is_refused_and_cancelled(self):
        r = self.r
        r.obj(10, "wl_data_device")
        r.obj(11, "wl_data_source")
        r.obj(12, "wl_surface")
        r.send(10, req("wl_data_device", "start_drag"), [11, 12, 0, self.serial])
        self.assertEqual(r.to_shell(), [])
        got = r.to_app()
        self.assertEqual([(o, op) for o, op, _ in got], [(11, ev("wl_data_source", "cancelled").opcode)])

    def test_interactive_move_and_popup_grab_never_reach_mutter(self):
        r = self.r
        r.obj(30, "xdg_toplevel")
        r.obj(31, "wl_seat")
        r.send(30, req("xdg_toplevel", "move"), [31, self.serial])
        r.obj(32, "xdg_popup")
        r.send(32, req("xdg_popup", "grab"), [31, self.serial])
        self.assertEqual(r.to_shell(), [])


class Activation(unittest.TestCase):
    def test_activation_needs_your_recent_input(self):
        r = Rig()
        try:
            r.obj(40, "xdg_activation_v1")
            r.obj(41, "wl_surface")
            spec = req("xdg_activation_v1", "activate")
            r.send(40, spec, ["token", 41])
            self.assertEqual(r.to_shell(), [], "an agent-driven app must not switch YOUR workspace")
            r.relay.last_human_input = time.time()
            r.send(40, spec, ["token", 41])
            self.assertEqual(len(r.to_shell()), 1, "after your own input in the app it behaves natively")
        finally:
            r.close()


class Surfaces(unittest.TestCase):
    def test_destroyed_surface_is_forgotten(self):
        r = Rig()
        try:
            r.obj(2, "wl_compositor")
            r.obj(5, "wl_pointer")
            r.obj(6, "wl_keyboard")
            r.relay.pointers[5] = 9
            r.relay.keyboards[6] = 9
            r.send(2, req("wl_compositor", "create_surface"), [50])
            r.relay.p_client[5] = 50
            r.relay.k_client[6] = 50
            r.relay.agent_kbd_surface = 50
            r.send(50, req("wl_surface", "destroy"), [])
            self.assertIsNone(r.relay.p_client[5])
            self.assertIsNone(r.relay.k_client[6])
            self.assertIsNone(r.relay.agent_kbd_surface)
            # a real enter on another surface: no leave is synthesised for the dead one
            r.send(2, req("wl_compositor", "create_surface"), [51])
            r.to_shell()
            r.event(6, ev("wl_keyboard", "enter"), [77, 51, b""])
            names = [REG["wl_keyboard"].events[op].name for o, op, _ in r.to_app() if o == 6]
            self.assertNotIn("leave", names)
            self.assertIn("enter", names)
        finally:
            r.close()


REGISTRY_ID = 2


def offer_globals(rig, *interfaces):
    """The app asks for the registry and the compositor announces `interfaces` as names 1, 2, ... -> what the app sees."""
    rig.send(1, req("wl_display", "get_registry"), [REGISTRY_ID])
    rig.to_shell()
    for n, iface in enumerate(interfaces, 1):
        rig.event(REGISTRY_ID, ev("wl_registry", "global"), [n, iface, 1])
    spec = ev("wl_registry", "global")
    return [decode(spec, data, [])[1].decode() for o, op, data in rig.to_app() if o == REGISTRY_ID and op == spec.opcode]


class RigCase(unittest.TestCase):
    def rig(self, **options):
        r = Rig(**options)
        self.addCleanup(r.close)
        return r

    def assert_ends(self, rig, oid, spec, args):
        """The request ends the connection and nothing of it is queued for the compositor."""
        with self.assertRaises(wlproxy.RelayError):
            rig.send(oid, spec, args)
        self.assertEqual(list(rig.relay.s.out), [])
        self.assertEqual(rig.to_shell(), [])


class Binding(RigCase):
    """Every connection."""

    def bind(self, rig, name, iface, new=10):
        rig.send(REGISTRY_ID, req("wl_registry", "bind"), [name, (iface, 1, new)])

    def test_an_offered_global_binds(self):
        r = self.rig()
        offer_globals(r, "wl_compositor")
        self.bind(r, 1, "wl_compositor")
        self.assertEqual([o for o, _, _ in r.to_shell()], [REGISTRY_ID])
        self.assertEqual(r.relay.objs[10][0].name, "wl_compositor")

    def test_never_announced_hidden_or_mismatched_binds_end_the_connection(self):
        for name, iface in ((7, "wl_compositor"),                          # never announced
                            (2, "some_unknown_manager_v1"),                 # hidden: no XML for it
                            (2, "wl_compositor"),                           # hidden, under a harmless name
                            (1, "zwp_keyboard_shortcuts_inhibit_manager_v1")):   # offered as something else
            with self.subTest(name=name, iface=iface):
                r = self.rig()
                self.assertEqual(offer_globals(r, "wl_compositor", "some_unknown_manager_v1"), ["wl_compositor"])
                self.assert_ends(r, REGISTRY_ID, req("wl_registry", "bind"), [name, (iface, 1, 10)])

    def test_a_bind_that_crosses_global_remove_is_left_to_the_compositor(self):
        r = self.rig()
        offer_globals(r, "wl_output")
        r.event(REGISTRY_ID, ev("wl_registry", "global_remove"), [1])
        self.bind(r, 1, "wl_output")
        self.assertEqual(len(r.to_shell()), 1)

    def test_reusing_a_live_object_id_ends_the_connection(self):
        # destroy then reuse at once: the delete_id of the first object would make the relay forget the second one, and
        # requests on it would pass unfiltered
        r = self.rig()
        r.obj(3, "wl_compositor")
        r.send(3, req("wl_compositor", "create_region"), [4])
        r.send(4, req("wl_region", "destroy"), [])
        r.to_shell()
        self.assert_ends(r, 1, req("wl_display", "get_registry"), [4])

    def test_an_id_is_free_again_after_delete_id(self):
        r = self.rig()
        r.send(1, req("wl_display", "sync"), [4])
        r.event(1, ev("wl_display", "delete_id"), [4])
        r.send(1, req("wl_display", "get_registry"), [4])
        self.assertEqual(len(r.to_shell()), 2)
        self.assertEqual(r.relay.objs[4][0].name, "wl_registry")

    def test_a_request_to_an_unknown_object_ends_the_connection(self):
        self.assert_ends(self.rig(), 99, req("wl_surface", "commit"), [])

    def test_an_event_for_an_unknown_object_still_passes(self):
        r = self.rig()
        r.event(99, ev("wl_callback", "done"), [1])
        self.assertEqual([o for o, _, _ in r.to_app()], [99])


class Clipboard(RigCase):
    """The clipboard is connected both ways: the app may read yours (paste, drag and drop) and set it."""
    REAL = 4999

    def rig_both(self):
        r = self.rig()
        r.relay.max_serial = 5000
        return r

    def test_receive_is_forwarded_into_the_workspace(self):
        r = self.rig_both()
        for iface in ("wl_data_offer", "zwp_primary_selection_offer_v1"):
            oid = 0xFF000000 if iface == "wl_data_offer" else 0xFF000001
            r.obj(oid, iface)
            rd, wr = os.pipe()
            os.set_blocking(rd, False)
            r.send(oid, req(iface, "receive"), ["text/plain", wr], fds=[wr])
            os.close(wr)
            data, fds, _, _ = socket.recv_fds(r.shell, 4096, 4)
            self.assertEqual((struct.unpack_from("<I", data)[0], len(fds)), (oid, 1))
            os.close(fds[0])
            os.close(rd)

    def test_selection_events_and_data_offers_pass(self):
        r = self.rig_both()
        for dev, new in (("wl_data_device", 0xFF000000), ("zwp_primary_selection_device_v1", 0xFF000001)):
            oid = 10 if dev == "wl_data_device" else 20
            r.obj(oid, dev)
            r.event(oid, ev(dev, "data_offer"), [new])
            r.event(oid, ev(dev, "selection"), [new])
            names = [REG[dev].events[op].name for o, op, _ in r.to_app() if o == oid]
            self.assertEqual(names, ["data_offer", "selection"])
            self.assertIn(new, r.relay.objs, "the offer exists for the app, so the relay must know it")

    def test_set_selection_reaches_the_shell_whatever_the_serial(self):
        r = self.rig_both()
        for dev, src in (("wl_data_device", "wl_data_source"),
                         ("zwp_primary_selection_device_v1", "zwp_primary_selection_source_v1")):
            r.obj(10, dev)
            r.obj(11, src)
            r.send(10, req(dev, "set_selection"), [11, self.REAL])
            self.assertEqual(len(r.to_shell()), 1)
            r.send(10, req(dev, "set_selection"), [0, self.REAL])          # clearing yours counts as setting it
            self.assertEqual(len(r.to_shell()), 1)
            r.send(10, req(dev, "set_selection"), [11, r.relay.next_serial()])
            self.assertEqual(r.to_shell(), [], "the agent's serials never reach Mutter")
            self.assertEqual(r.to_app(), [], "never cancelled: the app pastes what it copied itself")

    def test_drag_with_a_real_serial_passes(self):
        r = self.rig_both()
        r.obj(10, "wl_data_device")
        r.obj(11, "wl_data_source")
        r.obj(12, "wl_surface")
        r.send(10, req("wl_data_device", "start_drag"), [11, 12, 0, self.REAL])
        self.assertEqual(len(r.to_shell()), 1)
        self.assertEqual(r.to_app(), [])


class Serve(unittest.TestCase):
    def test_a_relay_that_cannot_open_its_control_socket_says_why(self):
        tmp = tempfile.mkdtemp(prefix="awwl-")
        self.addCleanup(shutil.rmtree, tmp, True)
        upstream = socket.socket(socket.AF_UNIX)
        self.addCleanup(upstream.close)
        upstream.bind(os.path.join(tmp, "up"))
        upstream.listen(1)
        listen, logfile = os.path.join(tmp, "relay"), os.path.join(tmp, "log")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        p = subprocess.Popen([sys.executable, "-m", "aw.wlproxy", "serve", "--listen", listen, "--upstream",
                              os.path.join(tmp, "up"), "--ctl-dir", os.path.join(tmp, "c" * 120), "--log", logfile],
                             cwd=root)

        def stop():
            p.send_signal(signal.SIGTERM)
            p.wait(5)
        self.addCleanup(stop)
        app = socket.socket(socket.AF_UNIX)
        self.addCleanup(app.close)
        end = time.monotonic() + 10
        while True:
            try:
                app.connect(listen)
                break
            except (FileNotFoundError, ConnectionRefusedError):
                self.assertLess(time.monotonic(), end, "the relay did not start")
                time.sleep(0.02)
        text = ""
        while "failed" not in text and time.monotonic() < end:
            time.sleep(0.02)
            with open(logfile) as f:
                text = f.read()
        self.assertIn("path too long", text)

    def test_options_reach_serve(self):
        with mock.patch.object(wlproxy, "serve", return_value=0) as serve:
            self.assertEqual(wlproxy.main(["serve", "--listen", "/l", "--upstream", "/u"]), 0)
        self.assertEqual(serve.call_args.args, ("/l", "/u", None, None, None, False))

    def test_a_served_relay_filters_and_ends_a_bad_connection(self):
        tmp = tempfile.mkdtemp(prefix="awwl-")
        self.addCleanup(shutil.rmtree, tmp, True)
        upstream = socket.socket(socket.AF_UNIX)
        self.addCleanup(upstream.close)
        upstream.bind(os.path.join(tmp, "up"))
        upstream.listen(1)
        upstream.settimeout(10)
        listen = os.path.join(tmp, "relay")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        p = subprocess.Popen([sys.executable, "-m", "aw.wlproxy", "serve", "--listen", listen, "--upstream",
                              os.path.join(tmp, "up"), "--log", os.path.join(tmp, "log")], cwd=root)

        def stop():
            p.send_signal(signal.SIGTERM)
            p.wait(5)
        self.addCleanup(stop)
        end = time.monotonic() + 10
        while not os.path.exists(listen) and time.monotonic() < end:
            time.sleep(0.02)
        app = socket.socket(socket.AF_UNIX)
        self.addCleanup(app.close)
        app.settimeout(10)
        for _ in range(100):                      # bound, not yet listening
            try:
                app.connect(listen)
                break
            except ConnectionRefusedError:
                time.sleep(0.02)
        shell, _ = upstream.accept()
        self.addCleanup(shell.close)
        shell.settimeout(10)
        spec = req("wl_display", "get_registry")
        app.sendall(encode(1, spec.opcode, spec, [2]))
        self.assertEqual(len(shell.recv(4096)), 12)
        glob = ev("wl_registry", "global")
        shell.sendall(encode(2, glob.opcode, glob, [1, "some_unknown_manager_v1", 1])
                      + encode(2, glob.opcode, glob, [2, "wl_compositor", 4]))
        data = app.recv(4096)
        self.assertEqual(decode(glob, data, [])[:2], [2, b"wl_compositor"])
        bind = req("wl_registry", "bind")
        name = b"some_unknown_manager_v1\0"
        body = struct.pack("<II", 1, len(name)) + name + b"\0" * (-len(name) % 4) + struct.pack("<II", 1, 3)
        app.sendall(struct.pack("<II", 2, ((8 + len(body)) << 16) | bind.opcode) + body)
        self.assertEqual(app.recv(4096), b"", "the connection ends")
        self.assertEqual(shell.recv(4096), b"", "and the bind never reached the compositor")


if __name__ == "__main__":
    unittest.main()
