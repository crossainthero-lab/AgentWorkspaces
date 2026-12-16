#!/usr/bin/python3
"""TEST STAND-IN app for the isolated-shell suites: a plain GTK4 window with a given title and app id.

    standin_app.py TITLE APP_ID

Used for your own windows on the desktops, and (connected through an AgentWorkspaces relay) as an agent's app."""
import sys
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib

title = sys.argv[1] if len(sys.argv) > 1 else "Test window"
app_id = sys.argv[2] if len(sys.argv) > 2 else "dev.agentworkspaces.TestApp"
GLib.set_prgname(app_id)  # GTK4 on Wayland reports the program name as the xdg app_id


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=app_id)

    def do_activate(self):
        w = Gtk.ApplicationWindow(application=self, title=title)
        w.set_default_size(900, 500)
        css = Gtk.CssProvider()
        css.load_from_string("label { font-size: 40px; font-weight: 700; padding: 40px; }")
        Gtk.StyleContext.add_provider_for_display(w.get_display(), css, 800)
        w.set_child(Gtk.Label(label=title))
        w.present()


App().run([])
