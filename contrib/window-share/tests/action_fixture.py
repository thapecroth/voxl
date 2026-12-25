#!/usr/bin/env python3
"""Two GTK windows in one process for testing scoped actions."""
import json
import os
from pathlib import Path
import signal
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

state_file = Path(sys.argv[1])
state = {}
windows = []
boxes = {}
buttons = {}


def save():
    active = next((label for label, window in windows if window.is_active()), None)
    state["active"] = active
    temp = state_file.with_suffix(".pending")
    temp.write_text(json.dumps(state), encoding="utf-8")
    temp.replace(state_file)


def changed(widget, title):
    state[title]["text"] = widget.get_text()
    save()


def pressed(_widget, title):
    state[title]["presses"] += 1
    save()


def closed(_window, title):
    state[title]["closed"] = True
    save()


for title in ("Voxl test selected ", "Voxl test other"):
    state[title] = {"presses": 0, "text": "", "closed": False}
    window = Gtk.Window(title=title)
    window.set_default_size(340, 150)
    window.move(15 if not windows else 380, 15)
    windows.append((title, window))
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_border_width(12)
    window.add(box)
    boxes[title] = box
    entry = Gtk.Entry()
    entry.get_accessible().set_name("Message")
    entry.connect("changed", changed, title)
    box.pack_start(entry, False, False, 0)
    button = Gtk.Button(label="Apply")
    buttons[title] = button
    button.connect("clicked", pressed, title)
    box.pack_start(button, False, False, 0)
    window.connect("destroy", closed, title)
    window.connect("notify::is-active", lambda *_: save())
    window.show_all()


def ready():
    windows[1][1].present()
    save()
    print("GTK_FIXTURE_READY", os.getpid(), flush=True)
    return False


def close_selected():
    windows[0][1].destroy()
    return False


def move_selected_button():
    selected, other = windows[0][0], windows[1][0]
    button = buttons[selected]
    boxes[selected].remove(button)
    boxes[other].pack_start(button, False, False, 0)
    button.show()
    state["button_moved"] = True
    save()
    return False


def duplicate_title():
    title, _ = windows[0]
    windows[1][1].set_title(title)
    state["duplicate_title"] = True
    save()
    return False


GLib.idle_add(ready)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, close_selected)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, move_selected_button)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGWINCH, duplicate_title)
GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
Gtk.main()
