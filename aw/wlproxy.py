"""Per-application Wayland relay for native agent workspaces.

Why it exists
-------------
In a native agent workspace the agent's apps are ordinary clients of YOUR GNOME Shell (Mutter): native windows,
decorations, scaling, tiling, dock, overview, everything GNOME does. But Mutter has one seat: one pointer and one
keyboard focus. Input sent through Mutter would move your pointer and take your keyboard focus. So agent input does
not go through Mutter: every agent app reaches Mutter THROUGH this relay, and the relay delivers pointer and keyboard
events to that one app directly, on the app's own wl_pointer / wl_keyboard objects, while its window stays where it is
(normally on the agent workspace you are not looking at). Your pointer, keyboard focus and windows are not involved.

Everything else is relayed unchanged in both directions (buffers, dmabufs, fences, clipboard offers, ...), so the
window Mutter draws is the app's own window.

What is changed on the wire, and why
------------------------------------
* Globals whose protocol XML is unknown are hidden (a relay must know every message signature to pass file
  descriptors and follow new objects), and advertised versions are clamped to what the XML describes.
* Pointer and keyboard focus are virtualised per app: enter/leave are inserted so the app always sees a consistent
  sequence while the agent and you take turns.
* Requests that carry a SYNTHETIC serial (one Mutter never issued) are not forwarded where Mutter would refuse them
  or act on your seat: xdg_popup.grab (the popup is shown without a Mutter grab and the relay emulates the grab for
  the agent), interactive move / resize / window menu, set_cursor, start_drag, clipboard set_selection, titlebar
  gestures.
* A selection the app claims during agent input (Ctrl+A, Shift+arrows, Ctrl+C) stays with the app: the claim never
  reaches Mutter, so YOUR clipboard and primary selection are untouched, and the source is NOT cancelled, so the app
  keeps its text selected and can paste what it copied into itself (toolkits read their own clipboard locally).

What an app may not do
----------------------
* Every connection: binding a global the relay hid or never announced (or under another interface name), reusing the id
  of an object that is still alive and talking to an object that does not exist all end the connection. The last two are
  what would let an app desynchronise the relay's object table and get unfiltered messages to Mutter.
* The clipboard is connected both ways: the app may read your clipboard and set it, drag and drop included. An app can
  always paste what it copied itself.

Process model
-------------
`serve` runs one listener per agent workspace (its socket is the WAYLAND_DISPLAY of the workspace's apps) and forks
one relay per client connection. Each relay opens its OWN connection to Mutter, so Mutter sees the relay's pid on that
app's windows: the extension uses it to recognise agent windows, and GNOME's "Force Quit" on a hung app ends only
that app's relay. Each relay answers JSON-line commands on <ctl-dir>/<pid>.sock (owner-only directory).

Stdlib only.
"""
from __future__ import annotations

import argparse
import collections
import errno
import json
import mmap
import os
import selectors
import signal
import socket
import struct
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
PROTOCOL_DIRS = ("/usr/share/wayland", "/usr/share/wayland-protocols", os.path.join(HERE, "protocols"))
SERVER_ID_START = 0xFF000000
MAX_FDS_PER_MSG = 28

BTN = {"left": 0x110, "right": 0x111, "middle": 0x112, "back": 0x116, "forward": 0x115}

_TYPES = {"int": "i", "uint": "u", "fixed": "f", "string": "s", "object": "o", "new_id": "n", "array": "a", "fd": "h"}


# ---- protocol tables -------------------------------------------------------------------------------------------

class MsgSpec:
    __slots__ = ("name", "opcode", "sig", "ifaces", "names", "nfd", "has_new", "destructor", "since", "serial_idx")

    def __init__(self, el, opcode):
        self.name = el.get("name")
        self.opcode = opcode
        args = el.findall("arg")
        self.sig = tuple(_TYPES[a.get("type")] for a in args)
        self.ifaces = tuple(a.get("interface") for a in args)
        self.names = tuple(a.get("name") for a in args)
        self.nfd = self.sig.count("h")
        self.has_new = "n" in self.sig
        self.destructor = el.get("type") == "destructor"
        self.since = int(el.get("since", "1"))
        self.serial_idx = next((i for i, (n, t) in enumerate(zip(self.names, self.sig))
                                if n == "serial" and t == "u"), -1)


class IfaceSpec:
    __slots__ = ("name", "version", "requests", "events", "req_by_name", "ev_by_name")

    def __init__(self, el):
        self.name = el.get("name")
        self.version = int(el.get("version", "1"))
        self.requests: List[MsgSpec] = []
        self.events: List[MsgSpec] = []
        for child in el:
            if child.tag == "request":
                self.requests.append(MsgSpec(child, len(self.requests)))
            elif child.tag == "event":
                self.events.append(MsgSpec(child, len(self.events)))
        self.req_by_name = {m.name: m for m in self.requests}
        self.ev_by_name = {m.name: m for m in self.events}


REGISTRY: Dict[str, IfaceSpec] = {}


def load_registry(dirs=PROTOCOL_DIRS) -> Dict[str, IfaceSpec]:
    """Every interface described by an XML file under `dirs`; for an interface described twice, the newer version."""
    if REGISTRY:
        return REGISTRY
    for d in dirs:
        for root, _dirs, files in os.walk(d):
            for fn in sorted(files):
                if not fn.endswith(".xml"):
                    continue
                try:
                    proto = ET.parse(os.path.join(root, fn)).getroot()
                except (ET.ParseError, OSError):
                    continue
                if proto.tag != "protocol":
                    continue
                for el in proto.findall("interface"):
                    spec = IfaceSpec(el)
                    old = REGISTRY.get(spec.name)
                    if old is None or spec.version > old.version:
                        REGISTRY[spec.name] = spec
    return REGISTRY


# ---- wire format -------------------------------------------------------------------------------------------------

def _pad(n: int) -> int:
    return (n + 3) & ~3


def decode(spec: MsgSpec, data: bytes, fds: List[int]) -> List[Any]:
    """Arguments of one message (header included in `data`). `fds` are this message's descriptors, in order."""
    out: List[Any] = []
    off = 8
    fi = 0
    for t, iface in zip(spec.sig, spec.ifaces):
        if t in "iuofn" and not (t == "n" and iface is None):
            v = struct.unpack_from("<i" if t in "if" else "<I", data, off)[0]
            off += 4
            out.append(v)
        elif t == "n":                         # wl_registry.bind: untyped new_id = (interface, version, id)
            n = struct.unpack_from("<I", data, off)[0]
            name = data[off + 4:off + 4 + n - 1].decode("utf-8", "replace") if n else ""
            off += 4 + _pad(n)
            ver, oid = struct.unpack_from("<II", data, off)
            off += 8
            out.append((name, ver, oid))
        elif t == "s":
            n = struct.unpack_from("<I", data, off)[0]
            out.append(None if n == 0 else bytes(data[off + 4:off + 4 + n - 1]))
            off += 4 + _pad(n)
        elif t == "a":
            n = struct.unpack_from("<I", data, off)[0]
            out.append(bytes(data[off + 4:off + 4 + n]))
            off += 4 + _pad(n)
        elif t == "h":
            out.append(fds[fi] if fi < len(fds) else -1)
            fi += 1
    return out


def encode(obj: int, opcode: int, spec: MsgSpec, args: List[Any]) -> bytes:
    body = bytearray()
    for t, v in zip(spec.sig, args):
        if t == "i" or t == "f":
            body += struct.pack("<i", int(v))
        elif t in "uon":
            body += struct.pack("<I", int(v or 0) & 0xFFFFFFFF)
        elif t == "s":
            if v is None:
                body += struct.pack("<I", 0)
            else:
                b = (v.encode() if isinstance(v, str) else v) + b"\0"
                body += struct.pack("<I", len(b)) + b + b"\0" * (_pad(len(b)) - len(b))
        elif t == "a":
            b = bytes(v or b"")
            body += struct.pack("<I", len(b)) + b + b"\0" * (_pad(len(b)) - len(b))
        elif t == "h":
            pass
    size = 8 + len(body)
    return struct.pack("<II", obj, (size << 16) | opcode) + bytes(body)


def fixed(v: float) -> int:
    return int(round(v * 256.0))


def unfixed(v: int) -> float:
    return v / 256.0


def now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


# ---- one end of the relay ------------------------------------------------------------------------------------------

class Side:
    def __init__(self, sock: socket.socket, name: str):
        self.sock = sock
        self.name = name
        sock.setblocking(False)
        self.inbuf = bytearray()
        self.inpos = 0
        self.infds: collections.deque = collections.deque()
        self.out: collections.deque = collections.deque()    # segments: [bytes, fds]
        self.closed = False

    def read(self) -> bool:
        try:
            data, fds, _flags, _addr = socket.recv_fds(self.sock, 65536, MAX_FDS_PER_MSG * 4,
                                                       socket.MSG_CMSG_CLOEXEC)
        except (BlockingIOError, InterruptedError):
            return True
        except OSError:
            self.closed = True
            return False
        self.infds.extend(fds)
        if not data:
            self.closed = True
            return False
        if self.inpos:
            del self.inbuf[:self.inpos]
            self.inpos = 0
        self.inbuf += data
        return True

    def messages(self):
        buf = self.inbuf
        while len(buf) - self.inpos >= 8:
            obj, opsize = struct.unpack_from("<II", buf, self.inpos)
            size = opsize >> 16
            if size < 8:
                raise ValueError(f"malformed message from {self.name} (size {size})")
            if len(buf) - self.inpos < size:
                break
            data = bytes(buf[self.inpos:self.inpos + size])
            self.inpos += size
            yield obj, opsize & 0xFFFF, data

    def take_fds(self, n: int) -> List[int]:
        out = []
        for _ in range(n):
            if not self.infds:
                break
            out.append(self.infds.popleft())
        return out

    def queue(self, data: bytes, fds: Optional[List[int]] = None):
        if fds:
            self.out.append([data, list(fds)])
        elif self.out and not self.out[-1][1] and len(self.out[-1][0]) < 32768:
            self.out[-1][0] += data
        else:
            self.out.append([bytearray(data), []])

    def flush(self) -> bool:
        """Send what is queued. False once the peer is gone. Descriptors travel with the first byte of the message
        that carries them, which is what libwayland expects."""
        while self.out:
            data, fds = self.out[0]
            try:
                if fds:
                    n = socket.send_fds(self.sock, [bytes(data)], fds)
                    for fd in fds:
                        os.close(fd)
                    self.out[0][1] = []
                else:
                    n = self.sock.send(data)
            except (BlockingIOError, InterruptedError):
                return True
            except OSError:
                self.closed = True
                return False
            if n < len(data):
                self.out[0][0] = bytearray(data[n:])
                return True
            self.out.popleft()
        return True

    def pending(self) -> bool:
        return bool(self.out)

    def close(self):
        for seg in self.out:
            for fd in seg[1]:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.out.clear()
        while self.infds:
            try:
                os.close(self.infds.popleft())
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---- the relay for one app connection ------------------------------------------------------------------------------

class Surface:
    __slots__ = ("id", "role", "xdg", "pending_buffer", "has_buffer")

    def __init__(self, sid):
        self.id, self.role, self.xdg = sid, None, None
        self.pending_buffer = None
        self.has_buffer = False


class Toplevel:
    __slots__ = ("id", "xdg", "title", "app_id", "seq", "parent", "states", "size")

    def __init__(self, tid, xdg, seq):
        self.id, self.xdg, self.seq = tid, xdg, seq
        self.title = self.app_id = None
        self.parent = None
        self.states = b""
        self.size = (0, 0)


class Popup:
    __slots__ = ("id", "xdg", "parent_xdg", "pos", "configured", "done", "agent_grab", "seq")

    def __init__(self, pid, xdg, parent_xdg, seq):
        self.id, self.xdg, self.parent_xdg, self.seq = pid, xdg, parent_xdg, seq
        self.pos = (0, 0, 0, 0)
        self.configured = self.done = self.agent_grab = False


class RelayError(Exception):
    pass


class Relay:
    def __init__(self, client: socket.socket, server: socket.socket, log=None):
        self.reg = load_registry()
        self.c = Side(client, "app")
        self.s = Side(server, "compositor")
        self.log = log or (lambda *a: None)
        self.objs: Dict[int, Tuple[IfaceSpec, int]] = {1: (self.reg["wl_display"], 1)}
        self.hidden_globals: set = set()
        self.globals: Dict[int, str] = {}             # announced to the app: name -> interface (what it may bind)
        self.surfaces: Dict[int, Surface] = {}
        self.xdg: Dict[int, int] = {}                 # xdg_surface -> wl_surface
        self.subsurfaces: Dict[int, List[int]] = {}   # wl_subsurface -> [wl_surface, parent wl_surface, x, y]
        self.geom: Dict[int, Tuple[int, int, int, int]] = {}   # xdg_surface -> window geometry
        self.role_of_xdg: Dict[int, Tuple[str, int]] = {}      # xdg_surface -> ("toplevel"|"popup", id)
        self.toplevels: Dict[int, Toplevel] = {}
        self.popups: Dict[int, Popup] = {}
        self.pointers: Dict[int, int] = {}            # wl_pointer -> version
        self.keyboards: Dict[int, int] = {}           # wl_keyboard -> version
        self.seats: Dict[int, int] = {}
        self.data_sources: set = set()
        self._seq = 0
        # focus as the app sees it (client) and as Mutter has it (real), per object
        self.p_client: Dict[int, Optional[int]] = {}
        self.p_real: Dict[int, Optional[int]] = {}
        self.p_real_pos: Dict[int, Tuple[int, int]] = {}
        self.k_client: Dict[int, Optional[int]] = {}
        self.k_real: Dict[int, Optional[int]] = {}
        self.real_mods = (0, 0, 0, 0)
        self.client_mods: Dict[int, Tuple[int, int, int, int]] = {}
        self.keymap_text: Optional[bytes] = None
        self._xkb = None
        self.max_serial = 0
        self.synthetic: "collections.OrderedDict[int, None]" = collections.OrderedDict()
        self.agent_kbd_surface: Optional[int] = None
        self.agent_ptr_pos: Optional[Tuple[float, float]] = None
        self.last_human_input = 0.0
        self.grab_surface: Optional[Tuple[int, float, float]] = None   # agent drag: (surface, screen dx, dy)
        self._grab_button = BTN["left"]
        self._swallow_release: set = set()
        self.client_pid = 0
        self.stats = {"requests": 0, "events": 0, "injected": 0, "dropped": 0}

    # ---- relaying ----------------------------------------------------------------------------------------------

    def pump(self, side: Side):
        to_server = side is self.c
        other = self.s if to_server else self.c
        for obj, opcode, data in side.messages():
            entry = self.objs.get(obj)
            if entry is None:
                if to_server:
                    # no filter could apply to it, and a well-behaved app never talks to an object that does not exist
                    raise RelayError(f"request to unknown object {obj} (opcode {opcode})")
                # An event for an object we do not know: we cannot know its fds. Pass it through as bytes; this only
                # happens after a bug (or for a destroyed object that carries no fds).
                self.log(f"unknown object {obj} from {side.name} (opcode {opcode}); passed through")
                other.queue(data)
                continue
            iface, ver = entry
            table = iface.requests if to_server else iface.events
            if opcode >= len(table):
                raise RelayError(f"{side.name}: {iface.name} has no {'request' if to_server else 'event'} {opcode}")
            spec = table[opcode]
            fds = side.take_fds(spec.nfd)
            if to_server:
                self.stats["requests"] += 1
                keep = self._on_request(obj, iface, ver, spec, data, fds)
            else:
                self.stats["events"] += 1
                keep = self._on_event(obj, iface, ver, spec, data, fds)
            if keep is False:
                self.stats["dropped"] += 1
                for fd in fds:
                    os.close(fd)
                continue
            if isinstance(keep, (bytes, bytearray)):
                data = keep
            other.queue(data, fds)

    def _new_objects(self, iface: IfaceSpec, ver: int, spec: MsgSpec, args: List[Any]):
        for t, child_iface, v in zip(spec.sig, spec.ifaces, args):
            if t != "n":
                continue
            if child_iface is None:
                name, bver, oid = v
                child = self.reg.get(name)
                if child is None:
                    raise RelayError(f"bind of unknown interface {name}")
                self.objs[oid] = (child, bver)
            else:
                child = self.reg.get(child_iface)
                if child is None:
                    raise RelayError(f"new object of unknown interface {child_iface}")
                self.objs[v] = (child, ver)

    def next_serial(self) -> int:
        s = (max(self.max_serial, next(reversed(self.synthetic), 0) if self.synthetic else 0) + 1) & 0xFFFFFFFF
        self.synthetic[s] = None
        while len(self.synthetic) > 4096:
            self.synthetic.popitem(last=False)
        return s

    def is_synthetic(self, serial: int) -> bool:
        return serial in self.synthetic

    # requests: app -> Mutter
    def _on_request(self, obj, iface, ver, spec, data, fds):
        name = iface.name
        if not (spec.has_new or spec.destructor or (name, spec.name) in _WATCHED_REQUESTS):
            return True
        args = decode(spec, data, fds)
        key = (name, spec.name)
        if key == ("wl_registry", "bind") and self.globals.get(args[0]) != args[1][0]:
            raise RelayError(f"bind of a global that was not offered: {args[1][0]!r} (name {args[0]})")
        if spec.has_new:
            for t, v in zip(spec.sig, args):
                oid = (v[2] if isinstance(v, tuple) else v) if t == "n" else None
                if oid in self.objs:
                    # libwayland reuses an id only after delete_id; a later delete_id would make us forget the new object
                    raise RelayError(f"{name}.{spec.name} reuses object id {oid}, which is still alive")
            self._new_objects(iface, ver, spec, args)
        if spec.serial_idx >= 0 and self.is_synthetic(args[spec.serial_idx]) and key in _SYNTHETIC_DROP:
            if key == ("xdg_popup", "grab"):
                p = self.popups.get(obj)
                if p:
                    p.agent_grab = True
            elif key == ("wl_data_device", "start_drag"):
                self._cancel_source(args[0])              # a drag needs the seat
            return False
        if key in _ACTIVATION_REQUESTS:
            if time.time() - self.last_human_input > HUMAN_ACTIVATION_WINDOW:
                return False
            return True
        if key == ("wl_compositor", "create_surface"):
            self.surfaces[args[0]] = Surface(args[0])
        elif key == ("wl_surface", "attach"):
            s = self.surfaces.get(obj)
            if s:
                s.pending_buffer = args[0]
        elif key == ("wl_surface", "commit"):
            s = self.surfaces.get(obj)
            if s and s.pending_buffer is not None:
                s.has_buffer = bool(s.pending_buffer)
                s.pending_buffer = None
        elif key == ("wl_surface", "destroy"):
            self.surfaces.pop(obj, None)
            self._forget_surface(obj)
        elif key == ("wl_subcompositor", "get_subsurface"):
            self.subsurfaces[args[0]] = [args[1], args[2], 0, 0]
        elif key == ("wl_subsurface", "set_position"):
            sub = self.subsurfaces.get(obj)
            if sub:
                sub[2:] = args[:2]
        elif key == ("wl_subsurface", "destroy"):
            self.subsurfaces.pop(obj, None)
        elif key == ("xdg_wm_base", "get_xdg_surface"):
            self.xdg[args[0]] = args[1]
            s = self.surfaces.get(args[1])
            if s:
                s.xdg = args[0]
        elif key == ("xdg_surface", "get_toplevel"):
            self._seq += 1
            self.toplevels[args[0]] = Toplevel(args[0], obj, self._seq)
            self.role_of_xdg[obj] = ("toplevel", args[0])
        elif key == ("xdg_surface", "get_popup"):
            self._seq += 1
            self.popups[args[0]] = Popup(args[0], obj, args[1], self._seq)
            self.role_of_xdg[obj] = ("popup", args[0])
        elif key == ("xdg_surface", "set_window_geometry"):
            self.geom[obj] = tuple(args[:4])
        elif key == ("xdg_surface", "destroy"):
            self.xdg.pop(obj, None)
            self.geom.pop(obj, None)
            self.role_of_xdg.pop(obj, None)
        elif key == ("xdg_toplevel", "set_title"):
            t = self.toplevels.get(obj)
            if t:
                t.title = (args[0] or b"").decode("utf-8", "replace")
        elif key == ("xdg_toplevel", "set_app_id"):
            t = self.toplevels.get(obj)
            if t:
                t.app_id = (args[0] or b"").decode("utf-8", "replace")
        elif key == ("xdg_toplevel", "set_parent"):
            t = self.toplevels.get(obj)
            if t:
                t.parent = args[0] or None
        elif key == ("xdg_toplevel", "destroy"):
            self.toplevels.pop(obj, None)
        elif key == ("xdg_popup", "destroy"):
            self.popups.pop(obj, None)
        elif key == ("wl_seat", "get_pointer"):
            self.pointers[args[0]] = ver
            self.p_client[args[0]] = None
            self.p_real[args[0]] = None
        elif key == ("wl_seat", "get_keyboard"):
            self.keyboards[args[0]] = ver
            self.k_client[args[0]] = None
            self.k_real[args[0]] = None
        elif key in (("wl_pointer", "release"),):
            self.pointers.pop(obj, None)
            self.p_real.pop(obj, None)              # no leave will follow: it must not look as if you were still there
            self.p_client.pop(obj, None)
        elif key in (("wl_keyboard", "release"),):
            self.keyboards.pop(obj, None)
            self.k_real.pop(obj, None)
            self.k_client.pop(obj, None)
        elif spec.destructor and obj >= SERVER_ID_START:
            self.objs.pop(obj, None)
        return True

    def _cancel_source(self, src: int):
        """A refused drag: tell the app, so it does not wait for a drop."""
        if src and src in self.objs:
            ev = self.objs[src][0].ev_by_name.get("cancelled")
            if ev:
                self.c.queue(encode(src, ev.opcode, ev, []))

    # events: Mutter -> app
    def _on_event(self, obj, iface, ver, spec, data, fds):
        name = iface.name
        watched = (name, spec.name) in _WATCHED_EVENTS
        if not (spec.has_new or spec.serial_idx >= 0 or watched):
            return True
        args = decode(spec, data, fds)
        if spec.has_new:
            self._new_objects(iface, ver, spec, args)
        if spec.serial_idx >= 0:
            s = args[spec.serial_idx]
            if s in self.synthetic:
                del self.synthetic[s]           # Mutter reached that number itself: it is a real serial now
            if ((s - self.max_serial) & 0xFFFFFFFF) < 0x80000000:
                self.max_serial = s
        if not watched:
            return True
        key = (name, spec.name)
        if key == ("wl_registry", "global"):
            gname, gface, gver = args
            gface_s = (gface or b"").decode()
            known = self.reg.get(gface_s)
            if known is None:
                self.hidden_globals.add(gname)
                return False
            self.globals[gname] = gface_s     # kept after global_remove: a bind already on its way is Mutter's to answer
            if gver > known.version:
                return encode(obj, spec.opcode, spec, [gname, gface, known.version])
            return True
        if key == ("wl_registry", "global_remove"):
            if args[0] in self.hidden_globals:
                self.hidden_globals.discard(args[0])
                return False
            return True
        if key in _SELECTION_EVENTS:
            # only this event: data_offer must pass, it creates a server-side id and libwayland allows no gaps in those
            return True
        if key == ("wl_display", "delete_id"):
            self.objs.pop(args[0], None)
            self.pointers.pop(args[0], None)
            self.keyboards.pop(args[0], None)
            return True
        if key == ("wl_keyboard", "keymap"):
            fmt, fd, size = args
            if fmt == 1 and fd >= 0:
                try:
                    with mmap.mmap(fd, size, mmap.MAP_PRIVATE, mmap.PROT_READ) as mm:
                        text = bytes(mm[:size])
                    if text != self.keymap_text:
                        self.keymap_text = text
                        self._xkb = None
                except (OSError, ValueError) as e:
                    self.log(f"could not read the keymap: {e}")
            return True
        if key == ("xdg_popup", "configure"):
            p = self.popups.get(obj)
            if p:
                p.pos = tuple(args[:4])
                p.configured = True
            return True
        if key == ("xdg_popup", "popup_done"):
            p = self.popups.get(obj)
            if p:
                p.done = True
            return True
        if key == ("xdg_toplevel", "configure"):
            t = self.toplevels.get(obj)
            if t:
                t.size = (args[0], args[1])
                t.states = args[2]
            return True
        return self._virtualise_input(obj, name, spec, args)

    # ---- focus virtualisation for REAL input (yours, through Mutter) ---------------------------------------------

    def _virtualise_input(self, obj, name, spec, args):
        ev = spec.name
        if name == "wl_pointer":
            if obj not in self.pointers:
                return True
            if ev == "enter":
                surface = args[1]
                self.p_real[obj] = surface
                self.p_real_pos[obj] = (args[2], args[3])
                cur = self.p_client.get(obj)
                if self._alive_surface(cur):    # the agent's pointer was in the app: it leaves before yours enters
                    self._ptr_event(obj, "leave", [self.next_serial(), cur])
                    self._ptr_event(obj, "frame", [])
                self.p_client[obj] = surface
                self.grab_surface = None
                return True
            if ev == "leave":
                self.p_real[obj] = None
                if self.p_client.get(obj) == args[1]:
                    self.p_client[obj] = None
                    return True
                return False
            if ev in ("motion", "button", "axis", "axis_discrete", "axis_value120", "axis_source", "axis_stop",
                      "axis_relative_direction"):
                real = self.p_real.get(obj)
                if ev == "motion":
                    self.p_real_pos[obj] = (args[1], args[2])
                if ev == "button":
                    self.last_human_input = time.time()
                if ev == "button" and args[3] == 1 and self.agent_grab_open() and not self._on_agent_popup(real):
                    # The agent has a menu open, shown without a Mutter grab (its grab request carried the agent's
                    # serial). Your click outside it does what the grab would have done: it closes the menu, and is
                    # not delivered.
                    self.dismiss_agent_popups()
                    self._swallow_release.add(args[2])
                    return False
                if ev == "button" and args[3] == 0 and args[2] in self._swallow_release:
                    self._swallow_release.discard(args[2])
                    return False
                if real is not None and self.p_client.get(obj) != real and self._alive_surface(real):
                    cur = self.p_client.get(obj)
                    if self._alive_surface(cur):
                        self._ptr_event(obj, "leave", [self.next_serial(), cur])
                    x, y = self.p_real_pos.get(obj, (0, 0))
                    self._ptr_event(obj, "enter", [self.next_serial(), real, x, y])
                    self.p_client[obj] = real
                return True
            return True
        if name == "wl_keyboard":
            if obj not in self.keyboards:
                return True
            if ev == "enter":
                surface = args[1]
                self.k_real[obj] = surface
                cur = self.k_client.get(obj)
                if self._alive_surface(cur):
                    self._kbd_event(obj, "leave", [self.next_serial(), cur])
                self.k_client[obj] = surface
                self.client_mods[obj] = self.real_mods
                return True
            if ev == "leave":
                self.k_real[obj] = None
                if self.k_client.get(obj) == args[1]:
                    self.k_client[obj] = None
                    return True
                return False
            if ev in ("key", "modifiers"):
                if ev == "modifiers":
                    self.real_mods = tuple(args[1:5])
                    self.client_mods[obj] = self.real_mods
                else:
                    self.last_human_input = time.time()
                real = self.k_real.get(obj)
                if real is not None and self.k_client.get(obj) != real and self._alive_surface(real):
                    cur = self.k_client.get(obj)
                    if self._alive_surface(cur):
                        self._kbd_event(obj, "leave", [self.next_serial(), cur])
                    self._kbd_event(obj, "enter", [self.next_serial(), real, b""])
                    self.k_client[obj] = real
                return True
        return True

    # ---- injection (the agent's input) -------------------------------------------------------------------------

    def _emit(self, obj: int, iface: str, ev: str, args: List[Any]):
        spec = self.reg[iface].ev_by_name[ev]
        self.c.queue(encode(obj, spec.opcode, spec, args))
        self.stats["injected"] += 1

    def _ptr_event(self, p: int, ev: str, args: List[Any]):
        if ev == "frame" and self.pointers.get(p, 0) < 5:
            return
        self._emit(p, "wl_pointer", ev, args)

    def _kbd_event(self, k: int, ev: str, args: List[Any]):
        self._emit(k, "wl_keyboard", ev, args)

    def _alive_surface(self, sid: Optional[int]) -> bool:
        return sid is not None and sid in self.surfaces

    def _forget_surface(self, sid: int):
        """The app destroyed a surface: no event may name it any more (its id can be reused for another object)."""
        for table in (self.p_client, self.p_real, self.k_client, self.k_real):
            for k, v in list(table.items()):
                if v == sid:
                    table[k] = None
        for k, v in list(self.subsurfaces.items()):
            if v[0] == sid:
                del self.subsurfaces[k]
        if self.agent_kbd_surface == sid:
            self.agent_kbd_surface = None
        if self.grab_surface and self.grab_surface[0] == sid:
            self.grab_surface = None

    def _on_agent_popup(self, surface: Optional[int]) -> bool:
        return any(p.agent_grab and self.xdg.get(p.xdg) == surface for p in self.open_popups())

    def pointer_to(self, surface: int, sx: float, sy: float):
        fx, fy = fixed(sx), fixed(sy)
        for p in list(self.pointers):
            cur = self.p_client.get(p)
            if cur != surface:
                if self._alive_surface(cur):
                    self._ptr_event(p, "leave", [self.next_serial(), cur])
                    self._ptr_event(p, "frame", [])
                self._ptr_event(p, "enter", [self.next_serial(), surface, fx, fy])
                self.p_client[p] = surface
            self._ptr_event(p, "motion", [now_ms(), fx, fy])
            self._ptr_event(p, "frame", [])

    def pointer_button(self, button: int, pressed: bool):
        serial = self.next_serial()
        for p in list(self.pointers):
            self._ptr_event(p, "button", [serial, now_ms(), button, 1 if pressed else 0])
            self._ptr_event(p, "frame", [])

    def pointer_scroll(self, dx: float, dy: float):
        t = now_ms()
        for p, ver in list(self.pointers.items()):
            if ver >= 5:
                self._ptr_event(p, "axis_source", [0])     # wheel
            for axis, d in ((0, dy), (1, dx)):
                if not d:
                    continue
                if ver >= 8:
                    self._ptr_event(p, "axis_value120", [axis, int(round(d * 120))])
                elif ver >= 5:
                    self._ptr_event(p, "axis_discrete", [axis, int(round(d))])
                self._ptr_event(p, "axis", [t, axis, fixed(d * 15.0)])
            self._ptr_event(p, "frame", [])

    def keyboard_to(self, surface: int):
        for k in list(self.keyboards):
            cur = self.k_client.get(k)
            if cur == surface:
                continue
            if self._alive_surface(cur):
                self._kbd_event(k, "leave", [self.next_serial(), cur])
            self._kbd_event(k, "enter", [self.next_serial(), surface, b""])
            self.k_client[k] = surface
            locked = self.real_mods[2]
            self._kbd_event(k, "modifiers", [self.next_serial(), 0, 0, locked, self.real_mods[3]])
            self.client_mods[k] = (0, 0, locked, self.real_mods[3])

    def set_mods(self, depressed: int):
        for k in list(self.keyboards):
            _d, lat, lock, grp = self.client_mods.get(k, self.real_mods)
            if (depressed, lat, lock, grp) == self.client_mods.get(k):
                continue
            self._kbd_event(k, "modifiers", [self.next_serial(), depressed, 0, lock, grp])
            self.client_mods[k] = (depressed, 0, lock, grp)

    def key(self, code: int, pressed: bool):
        serial = self.next_serial()
        for k in list(self.keyboards):
            self._kbd_event(k, "key", [serial, now_ms(), code, 1 if pressed else 0])

    def xkb(self):
        if self._xkb is None and self.keymap_text:
            from . import xkb
            self._xkb = xkb.Keymap(text=self.keymap_text)
        return self._xkb

    # ---- geometry: where the app's surfaces are on screen --------------------------------------------------------

    def _geom(self, xdg_id: int, fallback_size=(0, 0)) -> Tuple[int, int, int, int]:
        g = self.geom.get(xdg_id)
        if g:
            return g
        # no geometry set: it is the bounds of the surface and its subsurfaces, as Mutter computes it
        # (xwayland-satellite draws its titlebar as a subsurface above the window and sets none)
        kids = self._mapped_children(self.xdg.get(xdg_id))
        x = min([0] + [k[1] for k in kids])
        y = min([0] + [k[2] for k in kids])
        w, h = fallback_size
        return (x, y, w - x, h - y)

    def _mapped_children(self, parent: Optional[int]) -> List[Tuple[int, int, int]]:
        return [(s, x, y) for s, p, x, y in self.subsurfaces.values()
                if p == parent and (kid := self.surfaces.get(s)) is not None and kid.has_buffer]

    def popup_origin(self, p: Popup, tl_origin: Dict[int, Tuple[float, float]]) -> Optional[Tuple[float, float]]:
        """Screen position of the popup's WINDOW GEOMETRY origin (configure x/y are relative to the parent's)."""
        parent = p.parent_xdg
        role = self.role_of_xdg.get(parent)
        if role is None:
            return None
        if role[0] == "toplevel":
            o = tl_origin.get(role[1])
        else:
            pp = self.popups.get(role[1])
            o = self.popup_origin(pp, tl_origin) if pp else None
        if o is None:
            return None
        return (o[0] + p.pos[0], o[1] + p.pos[1])

    def open_popups(self) -> List[Popup]:
        out = []
        for p in self.popups.values():
            s = self.surfaces.get(self.xdg.get(p.xdg, -1))
            if p.configured and not p.done and s is not None and s.has_buffer:
                out.append(p)
        return sorted(out, key=lambda p: p.seq, reverse=True)      # newest (top-most) first

    def match_toplevels(self, frames: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        """Pair this app's toplevels with the windows GNOME reports for this relay's pid (`frames`: title, app_id,
        frame [x, y, w, h], seq = Mutter's stable sequence). Title + size first, then title, then creation order."""
        tls = [t for t in self.toplevels.values()
               if (s := self.surfaces.get(self.xdg.get(t.xdg, -1))) is not None and s.has_buffer]
        tls.sort(key=lambda t: t.seq)
        frames = sorted(frames, key=lambda f: f.get("seq", 0))
        out: Dict[int, Dict[str, Any]] = {}
        free = list(frames)

        def size_of(t):
            g = self._geom(t.xdg, t.size)
            return (g[2], g[3])

        for rule in ("title+size", "title", "order"):
            for t in tls:
                if t.id in out:
                    continue
                cands = []
                for f in free:
                    fs = tuple(f["frame"][2:4])
                    if rule == "title+size" and f.get("title") == t.title and fs == size_of(t):
                        cands.append(f)
                    elif rule == "title" and f.get("title") == t.title:
                        cands.append(f)
                    elif rule == "order":
                        cands.append(f)
                if len(cands) == 1 or (cands and rule == "order"):
                    out[t.id] = cands[0]
                    free.remove(cands[0])
        return out

    def hit(self, x: float, y: float, frames: List[Dict[str, Any]], target: Optional[Dict[str, Any]] = None):
        """Which of this app's surfaces is at screen point (x, y): (surface, sx, sy, kind, toplevel id).
        `frames` are this app's windows as GNOME reports them; `target` the one GNOME has on top at (x, y)."""
        pairs = self.match_toplevels(frames)
        tl_origin = {}
        for tid, f in pairs.items():
            tl_origin[tid] = (f["frame"][0], f["frame"][1])        # frame rect == window geometry (CSD)
        for p in self.open_popups():
            o = self.popup_origin(p, tl_origin)
            if o is None:
                continue
            w, h = p.pos[2], p.pos[3]
            if o[0] <= x < o[0] + w and o[1] <= y < o[1] + h:
                gx, gy, _gw, _gh = self._geom(p.xdg)
                return (self.xdg[p.xdg], x - o[0] + gx, y - o[1] + gy, "popup", p.id)
        cands = list(pairs.items())
        if target is not None:
            cands.sort(key=lambda kv: 0 if kv[1] is target or kv[1].get("seq") == target.get("seq") else 1)
        for tid, f in cands:
            fx, fy, fw, fh = f["frame"]
            if target is None and not (fx <= x < fx + fw and fy <= y < fy + fh):
                continue
            t = self.toplevels[tid]
            gx, gy, _gw, _gh = self._geom(t.xdg, t.size)
            sx, sy = x - fx + gx, y - fy + gy
            if t.xdg not in self.geom and (sx < 0 or sy < 0):
                for kid, kx, ky in self._mapped_children(self.xdg[t.xdg]):
                    if kx <= sx and ky <= sy and (kx < 0 or ky < 0):
                        return (kid, sx - kx, sy - ky, "subsurface", tid)
            return (self.xdg[t.xdg], sx, sy, "toplevel", tid)
        return None

    def dismiss_agent_popups(self) -> int:
        n = 0
        for p in self.open_popups():
            if p.agent_grab:
                self._emit(p.id, "xdg_popup", "popup_done", [])
                p.done = True
                n += 1
        return n

    def agent_grab_open(self) -> bool:
        return any(p.agent_grab for p in self.open_popups())

    def keyboard_target(self) -> Optional[int]:
        """Where agent keys go: the newest popup the agent opened (a menu), else the last surface it clicked."""
        for p in self.open_popups():
            if p.agent_grab:
                return self.xdg.get(p.xdg)
        s = self.agent_kbd_surface
        if s is not None and s in self.surfaces:
            return s
        return None

    # ---- commands -------------------------------------------------------------------------------------------------

    def command(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = req.get("op")
        if op == "state":
            return self.state()
        if op == "pointer":
            return self._cmd_pointer(req)
        if op == "dismiss":
            return {"dismissed": self.dismiss_agent_popups()}
        if op == "key":
            return self._cmd_key(req)
        if op == "type":
            return self._cmd_type(req)
        if op == "focus":
            return self._cmd_focus(req)
        raise RelayError(f"unknown op {op!r}")

    def state(self) -> Dict[str, Any]:
        tls = []
        for t in sorted(self.toplevels.values(), key=lambda t: t.seq):
            s = self.surfaces.get(self.xdg.get(t.xdg, -1))
            g = self._geom(t.xdg, t.size)
            tls.append({"id": t.id, "title": t.title, "app_id": t.app_id, "seq": t.seq, "mapped": bool(s and s.has_buffer),
                        "geometry": list(g), "parent": t.parent})
        pops = [{"id": p.id, "pos": list(p.pos), "agent_grab": p.agent_grab, "parent_xdg": p.parent_xdg}
                for p in self.open_popups()]
        return {"pid": os.getpid(), "client_pid": self.client_pid, "toplevels": tls, "popups": pops, "keymap": bool(self.keymap_text),
                "pointers": len(self.pointers), "keyboards": len(self.keyboards),
                "agent_grab_open": self.agent_grab_open(), "last_human_input": self.last_human_input,
                "stats": dict(self.stats)}

    def _cmd_pointer(self, req):
        if not self.pointers:
            raise RelayError("the app has no pointer object (it does not take pointer input)")
        x, y = float(req["x"]), float(req["y"])
        frames = req.get("frames") or []
        target = req.get("target")
        action = req.get("action", "move")
        if self.grab_surface and action in ("move", "up"):
            surface, gx, gy = self.grab_surface
            if self._alive_surface(surface):
                self.pointer_to(surface, x - gx, y - gy)
                self.agent_ptr_pos = (x, y)
                if action == "up":
                    self.pointer_button(self._grab_button, False)
                    self.grab_surface = None
                return {"hit": {"kind": "grab", "surface": surface, "x": round(x - gx, 1), "y": round(y - gy, 1)}}
            self.grab_surface = None
        h = self.hit(x, y, frames, target)
        grabbed = self.agent_grab_open()
        if h is None or (grabbed and h[3] != "popup" and action in ("click", "down")):
            # outside everything of this app, or outside the menu the agent opened: like a real grab, the click only
            # closes the menu
            if grabbed and action in ("click", "down"):
                n = self.dismiss_agent_popups()
                return {"hit": None, "dismissed": n}
            if h is None:
                raise RelayError(f"no window of this app at {x:.0f},{y:.0f}")
        surface, sx, sy, kind, rid = h
        self.pointer_to(surface, sx, sy)
        self.agent_ptr_pos = (x, y)
        button = BTN.get(req.get("button", "left"), req.get("button") if isinstance(req.get("button"), int) else 0x110)
        if action == "down":
            self.grab_surface = (surface, x - sx, y - sy)
            self._grab_button = button
        if action in ("click", "down", "up"):
            count = int(req.get("count", 1)) if action == "click" else 1
            for i in range(count):
                if action in ("click", "down"):
                    self.pointer_button(button, True)
                if action in ("click", "up"):
                    self.pointer_button(button, False)
            if action in ("click", "down") and kind == "toplevel":
                self.agent_kbd_surface = surface
            elif action in ("click", "down") and kind == "subsurface" and rid in self.toplevels:
                self.agent_kbd_surface = self.xdg.get(self.toplevels[rid].xdg)     # keys go to the window itself
        elif action == "scroll":
            self.pointer_scroll(float(req.get("dx", 0)), float(req.get("dy", 0)))
        return {"hit": {"kind": kind, "surface": surface, "x": round(sx, 1), "y": round(sy, 1), "id": rid}}

    def _focus_for_keys(self, req) -> int:
        s = self.keyboard_target()
        if s is None and req.get("frames"):
            # nothing clicked yet: the app's top-most window
            pairs = self.match_toplevels(req["frames"])
            top = req["frames"][0]
            for tid, f in pairs.items():
                if f is top or f.get("seq") == top.get("seq"):
                    s = self.xdg.get(self.toplevels[tid].xdg)
                    break
        if s is None:
            if not self.toplevels:
                raise RelayError("the app has no window to type into")
            t = max(self.toplevels.values(), key=lambda t: t.seq)
            s = self.xdg.get(t.xdg)
        if not self.keyboards:
            raise RelayError("the app has no keyboard object (it does not take keyboard input)")
        self.keyboard_to(s)
        return s

    def _cmd_focus(self, req):
        """The agent's keyboard to one window: the first of `frames` (the one GNOME reports first)."""
        frames = req.get("frames") or []
        if frames:
            top = frames[0]
            for tid, f in self.match_toplevels(frames).items():
                if f is top or f.get("seq") == top.get("seq"):
                    s = self.xdg.get(self.toplevels[tid].xdg)
                    if s is not None:
                        self.agent_kbd_surface = s
                        if self.keyboards:
                            self.keyboard_to(s)
                        return {"surface": s}
        return {"surface": self._focus_for_keys(req)}

    def _cmd_key(self, req):
        from .xkb import KEYS, MODIFIER_KEYS
        s = self._focus_for_keys(req)
        km = self.xkb()
        combo = str(req["combo"])
        parts = [p for p in combo.replace(" ", "").split("+") if p]
        if not parts:
            raise RelayError("empty key combination")
        mods = [p.lower() for p in parts[:-1]]
        last = parts[-1]
        mask = km.mod_mask(*mods) if km else 0
        code = KEYS.get(last.lower())
        extra_mask = 0
        if code is None and km:
            ck = km.char_to_key(last if len(last) == 1 else last.lower())
            if ck:
                code, extra_mask = ck
        if code is None:
            raise RelayError(f"unknown key {last!r}")
        mod_codes = [MODIFIER_KEYS[m] for m in mods if m in MODIFIER_KEYS]
        for mc in mod_codes:
            self.key(mc, True)
        self.set_mods(mask | extra_mask)
        self.key(code, True)
        self.key(code, False)
        for mc in reversed(mod_codes):
            self.key(mc, False)
        self.set_mods(self._rest_mods())
        return {"surface": s, "keycode": code}

    def _cmd_type(self, req):
        s = self._focus_for_keys(req)
        km = self.xkb()
        if km is None:
            raise RelayError("no keymap from the compositor yet")
        text = str(req["text"])
        missing = sorted({ch for ch in text if km.char_to_key(ch) is None})
        if missing:
            raise RelayError(f"these characters are not on the keyboard layout: {''.join(missing)!r}")
        shift = 42
        for ch in text:
            code, mask = km.char_to_key(ch)
            shifted = bool(mask & km.mod_mask("shift"))
            if shifted:
                self.key(shift, True)
            self.set_mods(mask)
            self.key(code, True)
            self.key(code, False)
            if shifted:
                self.key(shift, False)
            self.set_mods(0)
        self.set_mods(self._rest_mods())
        return {"surface": s, "typed": len(text)}

    def _rest_mods(self) -> int:
        return self.real_mods[0] if any(v is not None for v in self.k_real.values()) else 0


_WATCHED_REQUESTS = {
    ("wl_compositor", "create_surface"), ("wl_surface", "attach"), ("wl_surface", "commit"), ("wl_surface", "destroy"),
    ("xdg_wm_base", "get_xdg_surface"), ("xdg_surface", "get_toplevel"), ("xdg_surface", "get_popup"),
    ("xdg_surface", "set_window_geometry"), ("xdg_surface", "destroy"), ("xdg_toplevel", "set_title"),
    ("xdg_toplevel", "set_app_id"), ("xdg_toplevel", "set_parent"), ("xdg_toplevel", "destroy"),
    ("xdg_popup", "destroy"), ("xdg_popup", "grab"), ("wl_seat", "get_pointer"), ("wl_seat", "get_keyboard"),
    ("wl_pointer", "release"), ("wl_keyboard", "release"), ("xdg_toplevel", "move"), ("xdg_toplevel", "resize"),
    ("xdg_toplevel", "show_window_menu"), ("wl_pointer", "set_cursor"), ("wl_data_device", "start_drag"),
    ("wl_data_device", "set_selection"), ("zwp_primary_selection_device_v1", "set_selection"),
    ("gtk_surface1", "titlebar_gesture"), ("xdg_activation_v1", "activate"), ("gtk_surface1", "present"),
    ("wl_registry", "bind"), ("wl_data_offer", "receive"), ("zwp_primary_selection_offer_v1", "receive"),
    ("gtk_surface1", "set_dbus_properties"), ("gtk_surface1", "set_a11y_properties"),
    ("gtk_surface1", "request_focus"), ("gtk_shell1", "notify_launch"), ("gtk_shell1", "set_startup_id"),
    ("wl_subcompositor", "get_subsurface"), ("wl_subsurface", "set_position"), ("wl_subsurface", "destroy"),
}
# every request with which an app can ask the Shell to switch your view and keyboard to one of its windows
_ACTIVATION_REQUESTS = {("xdg_activation_v1", "activate"), ("gtk_surface1", "present"),
                        ("gtk_surface1", "request_focus")}
_SELECTION_EVENTS = {("wl_data_device", "selection"), ("zwp_primary_selection_device_v1", "selection")}
HUMAN_ACTIVATION_WINDOW = 8.0     # seconds after your own input in the app during which it may ask to be activated
_SYNTHETIC_DROP = {
    ("xdg_popup", "grab"), ("xdg_toplevel", "move"), ("xdg_toplevel", "resize"), ("xdg_toplevel", "show_window_menu"),
    ("wl_pointer", "set_cursor"), ("wl_data_device", "start_drag"), ("wl_data_device", "set_selection"),
    ("zwp_primary_selection_device_v1", "set_selection"), ("gtk_surface1", "titlebar_gesture"),
}
_WATCHED_EVENTS = {
    ("wl_registry", "global"), ("wl_registry", "global_remove"), ("wl_display", "delete_id"), ("wl_keyboard", "keymap"),
    ("xdg_popup", "configure"), ("xdg_popup", "popup_done"), ("xdg_toplevel", "configure"),
    ("wl_pointer", "enter"), ("wl_pointer", "leave"), ("wl_pointer", "motion"), ("wl_pointer", "button"),
    ("wl_pointer", "axis"), ("wl_pointer", "axis_discrete"), ("wl_pointer", "axis_value120"),
    ("wl_pointer", "axis_source"), ("wl_pointer", "axis_stop"), ("wl_pointer", "axis_relative_direction"),
    ("wl_keyboard", "enter"), ("wl_keyboard", "leave"), ("wl_keyboard", "key"), ("wl_keyboard", "modifiers"),
} | _SELECTION_EVENTS


# ---- the event loop of one relay process ----------------------------------------------------------------------------

def peer_exe(sock: socket.socket) -> Tuple[int, str]:
    cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, _uid, _gid = struct.unpack("3i", cred)
    try:
        return pid, os.path.basename(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return pid, ""


def run_relay(client: socket.socket, upstream_path: str, ctl_dir: Optional[str], log, client_pid: int = 0,
              upstream_exe: Optional[str] = None) -> int:
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    try:
        server.connect(upstream_path)
    except OSError as e:
        log(f"cannot reach the compositor at {upstream_path}: {e}")
        client.close()
        return 1
    if upstream_exe:
        # the socket must be served by YOUR desktop's compositor (GNOME Shell), not by whatever took its name
        pid, exe = peer_exe(server)
        if exe != upstream_exe:
            log(f"refusing: {upstream_path} is served by pid {pid} ({exe or 'unknown'}), not {upstream_exe}")
            server.close()
            client.close()
            return 1
    relay = Relay(client, server, log)
    relay.client_pid = client_pid
    sel = selectors.DefaultSelector()
    sel.register(relay.c.sock, selectors.EVENT_READ, "c")
    sel.register(relay.s.sock, selectors.EVENT_READ, "s")
    ctl = None
    ctl_path = None
    if ctl_dir:
        ctl_path = os.path.join(ctl_dir, f"{os.getpid()}.sock")
        try:
            os.unlink(ctl_path)
        except FileNotFoundError:
            pass
        ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        old = os.umask(0o177)
        try:
            ctl.bind(ctl_path)
        finally:
            os.umask(old)
        ctl.listen(4)
        ctl.setblocking(False)
        sel.register(ctl, selectors.EVENT_READ, "ctl")
    ctl_bufs: Dict[socket.socket, bytearray] = {}
    want_write = {"c": False, "s": False}

    def sync_write(side_key, side):
        need = side.pending()
        if need != want_write[side_key]:
            want_write[side_key] = need
            sel.modify(side.sock, selectors.EVENT_READ | (selectors.EVENT_WRITE if need else 0), side_key)

    stop = {"v": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(v=True))
    rc = 0
    try:
        while not stop["v"]:
            for key, mask in sel.select(1.0):
                tag = key.data
                if tag in ("c", "s"):
                    side = relay.c if tag == "c" else relay.s
                    if mask & selectors.EVENT_READ:
                        if not side.read():
                            stop["v"] = True
                            break
                        relay.pump(side)
                    if mask & selectors.EVENT_WRITE:
                        side.flush()
                elif tag == "ctl":
                    try:
                        conn, _ = ctl.accept()
                    except OSError:
                        continue
                    # only our own uid may talk to a relay
                    cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    _pid, uid, _gid = struct.unpack("3i", cred)
                    if uid != os.getuid():
                        conn.close()
                        continue
                    conn.setblocking(False)
                    ctl_bufs[conn] = bytearray()
                    sel.register(conn, selectors.EVENT_READ, ("ctlc", conn))
                elif isinstance(tag, tuple) and tag[0] == "ctlc":
                    conn = tag[1]
                    try:
                        chunk = conn.recv(65536)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(conn)
                        ctl_bufs.pop(conn, None)
                        conn.close()
                        continue
                    buf = ctl_bufs[conn]
                    buf += chunk
                    while b"\n" in buf:
                        line, _, rest = bytes(buf).partition(b"\n")
                        buf[:] = rest
                        try:
                            req = json.loads(line)
                            res = {"ok": True, "result": relay.command(req)}
                        except Exception as e:      # a bad command must never take the app's connection down
                            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                        try:
                            conn.setblocking(True)
                            conn.sendall(json.dumps(res).encode() + b"\n")
                            conn.setblocking(False)
                        except OSError:
                            pass
            # flush what pumping and commands produced
            for side_key, side in (("s", relay.s), ("c", relay.c)):
                if side.pending():
                    if not side.flush():
                        stop["v"] = True
                sync_write(side_key, side)
            if relay.c.closed or relay.s.closed:
                break
    except RelayError as e:
        log(f"relay stopped: {e}")
        rc = 2
    except Exception as e:  # noqa: BLE001
        log(f"relay crashed: {type(e).__name__}: {e}")
        rc = 3
    finally:
        relay.c.close()
        relay.s.close()
        if ctl is not None:
            ctl.close()
            try:
                os.unlink(ctl_path)
            except OSError:
                pass
        for conn in ctl_bufs:
            conn.close()
    return rc


def serve(listen_path: str, upstream_path: str, ctl_dir: Optional[str], log_path: Optional[str] = None,
          upstream_exe: Optional[str] = None, with_x11: bool = False) -> int:
    """Accept app connections on `listen_path`; one forked relay per connection."""
    load_registry()
    logf = open(log_path, "a", buffering=1) if log_path else sys.stderr

    def log(msg):
        try:
            logf.write(f"{time.strftime('%H:%M:%S')} [{os.getpid()}] {msg}\n")
        except OSError:
            pass

    if ctl_dir:
        os.makedirs(ctl_dir, mode=0o700, exist_ok=True)
    xd = None
    if with_x11:
        # before the Wayland socket exists: whoever waits for that socket finds the display ready too
        from . import x11
        xd = x11.Display(os.path.dirname(os.path.abspath(listen_path)), listen_path, log)
        xd.open()
    try:
        os.unlink(listen_path)
    except FileNotFoundError:
        pass
    lsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    old = os.umask(0o177)
    try:
        lsock.bind(listen_path)
    finally:
        os.umask(old)
    lsock.listen(64)
    children: Dict[int, float] = {}
    stop = {"v": False}

    def on_term(*_):
        stop["v"] = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    log(f"listening on {listen_path} -> {upstream_path}")
    try:
        while not stop["v"]:
            xsocks = xd.waiting_on() if xd else []
            try:
                r, _, _ = __import__("select").select([lsock, *xsocks], [], [], 1.0)
            except InterruptedError:
                r = []
            while True:     # reap
                try:
                    pid, _st = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if pid == 0:
                    break
                if xd is not None and pid == xd.pid:
                    xd.on_exit(_st)
                children.pop(pid, None)
            for xs in xsocks:
                if xs in r and not stop["v"]:
                    xd.on_client(xs)
            if lsock not in r:
                continue
            try:
                conn, _ = lsock.accept()
            except OSError:
                continue
            cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            cpid, uid, _gid = struct.unpack("3i", cred)
            if uid != os.getuid():
                log(f"refused a connection from uid {uid}")
                conn.close()
                continue
            pid = os.fork()
            if pid == 0:
                lsock.close()
                if xd is not None:
                    xd.close_in_child()
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                code = 1
                try:
                    log(f"relay for app pid {cpid}")
                    code = run_relay(conn, upstream_path, ctl_dir, log, cpid, upstream_exe)
                except Exception as e:  # noqa: BLE001  (os._exit would discard it without a trace)
                    log(f"relay for app pid {cpid} failed: {type(e).__name__}: {e}")
                finally:
                    os._exit(code)
            conn.close()
            children[pid] = time.time()
    finally:
        if xd is not None:
            xd.close()
        lsock.close()
        try:
            os.unlink(listen_path)
        except OSError:
            pass
        for pid in list(children):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    return 0


def control(ctl_path: str, req: Dict[str, Any], timeout: float = 5.0) -> Dict[str, Any]:
    """Send one command to a relay and return its result (raises RelayError with the relay's message)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    s.settimeout(timeout)
    try:
        s.connect(ctl_path)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    res = json.loads(buf or b"{}")
    if not res.get("ok"):
        raise RelayError(res.get("error") or "no answer from the relay")
    return res["result"]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="aw.wlproxy", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve")
    sv.add_argument("--listen", required=True)
    sv.add_argument("--upstream", required=True)
    sv.add_argument("--ctl-dir")
    sv.add_argument("--log")
    sv.add_argument("--workspace", help="the AgentWorkspaces workspace this relay serves (the GNOME extension reads it "
                    "from the command line to recognise the windows)")
    sv.add_argument("--upstream-exe", help="refuse to relay unless the upstream socket is served by this program")
    sv.add_argument("--x11", action="store_true", help="give the workspace an X display (Xwayland, started on demand)")
    ck = sub.add_parser("check", help="list the interfaces the relay can pass through")
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        return serve(a.listen, a.upstream, a.ctl_dir, a.log, a.upstream_exe, a.x11)
    if a.cmd == "check":
        reg = load_registry()
        for n in sorted(reg):
            print(n, reg[n].version)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
