#!/usr/bin/python3
"""Two overlapping accessible windows for the private window share test."""

import json
import os
from pathlib import Path
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("GdkX11", "3.0")
gi.require_foreign("cairo")
from gi.repository import GdkX11, GLib, Gtk  # noqa: E402


runtime = Path(sys.argv[1])
state = {"target_presses": 0, "other_presses": 0, "target_text": "", "target_closed": False}


def save():
    temporary = runtime / "state.pending"
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, runtime / "state.json")


def make_window(title, prefix, color):
    window = Gtk.Window(title=title)
    window.set_default_size(480, 320)
    window.move(48, 48)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    area = Gtk.DrawingArea()
    box.pack_start(area, True, True, 0)
    button = Gtk.Button(label=f"{prefix} action")
    box.pack_start(button, False, False, 0)
    entry = Gtk.Entry()
    entry.get_accessible().set_name(f"{prefix} text")
    box.pack_start(entry, False, False, 0)

    def draw(_widget, context):
        rgb = (0.1, 0.85, 0.1) if prefix == "Target" and state["target_presses"] else color
        context.set_source_rgb(*rgb)
        context.paint()
        return False

    def press(_widget):
        state[f"{prefix.lower()}_presses"] += 1
        save()
        area.queue_draw()

    def change(widget):
        state[f"{prefix.lower()}_text"] = widget.get_text()
        save()

    area.connect("draw", draw)
    button.connect("clicked", press)
    entry.connect("changed", change)
    window.add(box)
    window.show_all()
    return window


target = make_window("Voxl target fixture", "Target", (0.9, 0.08, 0.08))
other = make_window("Voxl occluder fixture", "Other", (0.1, 0.1, 0.9))
other.get_window().raise_()


def report_ready():
    save()
    print(json.dumps({"target": target.get_window().get_xid(), "other": other.get_window().get_xid()}),
          flush=True)
    return False


def check_close():
    if (runtime / "close-target").exists() and not state["target_closed"]:
        target.destroy()
        state["target_closed"] = True
        save()
    return True


GLib.idle_add(report_ready)
GLib.timeout_add(75, check_close)
Gtk.main()
