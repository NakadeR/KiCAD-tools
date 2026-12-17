"""Pin introspection versions before importing GTK types."""

from threading import Thread

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Rsvg", "2.0")
gi.require_foreign("cairo")
from gi.repository import Gdk, GLib, Gtk, Rsvg  # noqa: E402

__all__ = ["Gtk", "Gdk", "GLib", "Rsvg", "background"]


def background(work, finish):
    def run():
        try:
            result = work()
        except Exception as exc:
            GLib.idle_add(finish, None, exc)
        else:
            GLib.idle_add(finish, result, None)

    Thread(target=run, daemon=True).start()
