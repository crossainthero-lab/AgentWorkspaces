"""Test fixture: a GTK4 window whose label counts up every 200 ms (so a capture shows whether it keeps drawing while
hidden), with an entry, a button and a drop-down whose use is logged to argv[1]."""
import sys
import time

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

log = open(sys.argv[1] if len(sys.argv) > 1 else "/dev/null", "a", buffering=1)
app = Gtk.Application(application_id=None)


def activate(a):
    w = Gtk.ApplicationWindow(application=a, title="Ticker")
    w.set_default_size(480, 320)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=16, margin_start=16, margin_end=16)
    label = Gtk.Label(label="0")
    label.add_css_class("title-1")
    entry = Gtk.Entry(placeholder_text="type here")
    button = Gtk.Button(label="Press me")
    drop = Gtk.DropDown.new_from_strings(["alpha", "beta", "gamma"])
    for c in (label, entry, button, drop):
        box.append(c)
    w.set_child(box)
    n = [0]

    def tick():
        n[0] += 1
        label.set_label(str(n[0]))
        return True
    GLib.timeout_add(200, tick)
    button.connect("clicked", lambda *_: log.write(f"clicked {time.time()}\n"))
    entry.connect("changed", lambda e: log.write(f"text {e.get_text()!r}\n"))
    drop.connect("notify::selected", lambda d, _p: log.write(f"selected {d.get_selected()}\n"))
    w.present()


app.connect("activate", activate)
app.run([sys.argv[0]])
