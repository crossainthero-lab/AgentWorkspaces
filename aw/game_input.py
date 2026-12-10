"""Bounded game input through workspace-local virtual Wayland devices."""
import math
import os
import time
from dataclasses import dataclass

from . import wl, xkb
from .session import BTN


@dataclass(frozen=True)
class GameStep:
    keys: tuple
    mods: tuple
    buttons: tuple
    dx: float
    dy: float
    duration_ms: int


def parse_step(p):
    """Validate all arguments before any input is sent."""
    def names(field, limit):
        v = p.get(field, [])
        if not isinstance(v, list) or len(v) > limit or any(not isinstance(x, str) for x in v):
            raise ValueError(f"{field} must be a list of at most {limit} names")
        return [x.lower() for x in v]

    keys, mods, buttons = [], [], []
    for name in names("keys", 12):
        if name in xkb.MODIFIER_KEYS:
            code = xkb.MODIFIER_KEYS[name]
            if code not in keys:
                mods.append(name)
        elif name in xkb.KEYS:
            code = xkb.KEYS[name]
        else:
            raise ValueError(f"unknown game key {name!r}")
        if code not in keys:
            keys.append(code)
    for name in names("buttons", 5):
        if name not in BTN:
            raise ValueError(f"unknown mouse button {name!r}")
        if BTN[name] not in buttons:
            buttons.append(BTN[name])
    delta = []
    for axis in ("dx", "dy"):
        val = p.get(axis, 0)
        if isinstance(val, bool) or not isinstance(val, (float, int)) or not -4096 <= val <= 4096 or not math.isfinite(val):
            raise ValueError(f"{axis} must be finite and within +/-4096")
        delta.append(float(val))
    duration = p.get("duration_ms", 100)
    if type(duration) is not int or not 0 <= duration <= 1000:
        raise ValueError("duration_ms must be an integer from 0 to 1000")
    if duration == 0 and (keys or buttons):
        raise ValueError("held keys/buttons require positive duration_ms")
    return GameStep(tuple(keys), tuple(mods), tuple(buttons), *delta, duration)


def execute_step(s, step, cancelled):
    """Hold multiple inputs, send relative motion, always release on return.

    Temporary devices keep game state separate from the ordinary input devices.
    Pointer constraints are negotiated by the application, not forced by this API.
    """
    keyboard = pointer = None
    held_keys, held_buttons = [], []
    with s.lock:
        if cancelled():
            return False
        try:
            if step.keys:
                keyboard = s.vkb_mgr.create_virtual_keyboard(s.seat)
                fd, mm = wl.make_shm_file(len(s.keymap.text))
                try:
                    mm[:] = s.keymap.text
                    keyboard.keymap(1, fd, len(s.keymap.text))
                finally:
                    mm.close()
                    os.close(fd)
            if step.buttons or step.dx or step.dy:
                pointer = s.vptr_mgr.create_virtual_pointer_with_output(s.seat, s.outputs[0]["proxy"])
            if keyboard is not None or pointer is not None:
                s.conn.roundtrip()
            if cancelled():
                return False
            if keyboard is not None:
                for code in step.keys:
                    if cancelled():
                        return False
                    held_keys.append(code)
                    keyboard.key(s._t(), code, 1)
                keyboard.modifiers(s.keymap.mod_mask(*step.mods), 0, 0, 0)
            if pointer is not None:
                for code in step.buttons:
                    if cancelled():
                        return False
                    held_buttons.append(code)
                    pointer.button(s._t(), code, 1)
                if step.dx or step.dy:
                    if cancelled():
                        return False
                    pointer.motion(s._t(), step.dx, step.dy)
                pointer.frame()
            deadline = time.monotonic() + step.duration_ms / 1000
            while True:
                if cancelled():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return True
                time.sleep(min(0.02, remaining))
        finally:
            try:
                if pointer is not None:
                    try:
                        for code in reversed(held_buttons):
                            pointer.button(s._t(), code, 0)
                        if held_buttons:
                            pointer.frame()
                    finally:
                        pointer.destroy()
            finally:
                if keyboard is not None:
                    try:
                        for code in reversed(held_keys):
                            keyboard.key(s._t(), code, 0)
                        keyboard.modifiers(0, 0, 0, 0)
                    finally:
                        keyboard.destroy()
            if keyboard is not None or pointer is not None:
                s.conn.roundtrip()
