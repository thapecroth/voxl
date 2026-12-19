#!/usr/bin/env python3
"""Integration test for the scoped CLI on a private X11 and D-Bus session."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

import sys


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))
from x11_owner import owner_pid

CLI = ROOT / "voxl-window"
SELECTED = "Voxl test selected "
OTHER = "Voxl test other"


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(3)
    if process.stdout:
        process.stdout.close()


def until(read, condition):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        value = read()
        if condition(value):
            return value
        time.sleep(0.04)
    raise AssertionError(f"condition not met, last observation: {value}")


def ready(process, prefix):
    with selectors.DefaultSelector() as poll:
        poll.register(process.stdout, selectors.EVENT_READ)
        if not poll.select(5):
            raise AssertionError(f"{prefix} timed out")
        line = process.stdout.readline().strip()
    assert line.startswith(prefix), (prefix, line, process.poll())


def run_cli(path, *args, accepted=True):
    result = subprocess.run(
        [CLI, "--socket", str(path), *args], check=False, capture_output=True, text=True, timeout=10,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == (0 if accepted else 1), (result.returncode, result.stdout, result.stderr)
    response = json.loads(result.stdout)
    assert response["ok"] is accepted, response
    return response


with ExitStack() as stack:
    scratch = Path(stack.enter_context(TemporaryDirectory(prefix="voxl-actions-")))
    paths = [scratch / name for name in ("config", "cache", "data", "runtime")]
    for directory in paths:
        directory.mkdir(mode=0o700)
    env = dict(
        os.environ, NO_AT_BRIDGE="0", GTK_A11Y="always", GIO_USE_VFS="local",
        XDG_CONFIG_HOME=str(paths[0]), XDG_CACHE_HOME=str(paths[1]),
        XDG_DATA_HOME=str(paths[2]), XDG_RUNTIME_DIR=str(paths[3]),
    )

    def start(*args):
        process = subprocess.Popen(
            args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        )
        stack.callback(stop, process)
        return process

    manager = start("xfwm4", "--compositor=off")

    def check_wm():
        return subprocess.run(
            ["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], env=env, check=True, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        ).stdout

    until(check_wm, lambda value: "window id #" in value)
    state_path = scratch / "fixture.json"
    fixture = start(sys.executable, str(TESTS / "action_fixture.py"), str(state_path))
    ready(fixture, "GTK_FIXTURE_READY")

    def read_state():
        return json.loads(state_path.read_text())

    until(read_state, lambda state: state["active"] == OTHER)

    def xprop(*args):
        return subprocess.run(
            ["xprop", *args], env=env, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        ).stdout

    windows = {
        name: int(xid, 16)
        for xid in re.findall(r"0x[0-9a-fA-F]+", xprop("-root", "_NET_CLIENT_LIST"))
        for name in (SELECTED, OTHER)
        if name in xprop("-id", xid, "_NET_WM_NAME")
    }
    selected_xid = windows[SELECTED]
    assert owner_pid(selected_xid) == owner_pid(windows[OTHER]) == fixture.pid
    assert owner_pid(0) is None and owner_pid(0xFFFFFFFF) is None
    xprop("-id", hex(selected_xid), "-f", "_NET_WM_PID", "32c", "-set", "_NET_WM_PID", str(manager.pid))
    assert str(manager.pid) in xprop("-id", hex(selected_xid), "_NET_WM_PID")
    assert owner_pid(selected_xid) == fixture.pid

    selected_socket = scratch / "selected.sock"
    other_socket = scratch / "other.sock"
    title_file = scratch / "selected-title"
    title_file.touch(mode=0o600)
    title_file.write_text(SELECTED, encoding="utf-8")
    title_links = scratch / "title-link"
    title_links.symlink_to(title_file)
    insecure_title = scratch / "insecure-title"
    insecure_title.write_text(SELECTED, encoding="utf-8")
    insecure_title.chmod(0o644)
    invalid_title = scratch / "invalid-title"
    invalid_title.touch(mode=0o600)
    invalid_title.write_bytes(b"\xff")
    oversized_title = scratch / "oversized-title"
    oversized_title.touch(mode=0o600)
    oversized_title.write_bytes(b"x" * (16 * 1024 + 1))
    denied_socket = scratch / "denied.sock"
    for rejected_title in (title_links, insecure_title, invalid_title, oversized_title):
        rejected = subprocess.run(
            [CLI, "serve", "--pid", str(fixture.pid), "--title-file", str(rejected_title), "--socket", str(denied_socket)],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
        )
        assert rejected.returncode == 1 and not denied_socket.exists(), rejected

    brokers = []
    for title_args, path in ((("--title-file", str(title_file)), selected_socket), (("--title", OTHER), other_socket)):
        process = start(CLI, "serve", "--pid", str(fixture.pid), *title_args, "--socket", str(path))
        ready(process, "VOXL_WINDOW_ACTIONS_READY")
        assert path.stat().st_mode & 0o777 == 0o600
        brokers.append(process)
    title_file.unlink()

    def handles(path):
        return {entry["name"]: entry["handle"] for entry in run_cli(path, "list")["controls"]}

    selected = handles(selected_socket)
    other = handles(other_socket)
    assert set(selected) == set(other) == {"Apply", "Message"}, (selected, other)
    assert set(selected.values()).isdisjoint(other.values())
    invalid = run_cli(selected_socket, "press", other["Apply"], accepted=False)
    assert "Unknown control handle" in invalid["error"], invalid
    assert read_state()[OTHER]["presses"] == 0

    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(2)
        connection.connect(str(selected_socket))
        request = {"op": "press", "handle": selected["Apply"], "window": OTHER}
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as response:
            assert json.loads(response.readline())["ok"] is False
    assert read_state()[SELECTED]["presses"] == 0

    test_text = "proof → scoped window"
    run_cli(selected_socket, "set-text", selected["Message"], test_text)
    run_cli(selected_socket, "press", selected["Apply"])
    state = until(read_state, lambda value: value[SELECTED]["presses"] == 1)
    assert state[SELECTED]["text"] == test_text, state
    assert state[OTHER] == {"presses": 0, "text": "", "closed": False}, state
    assert state["active"] == OTHER, state

    fixture.send_signal(signal.SIGUSR2)
    until(read_state, lambda value: value.get("button_moved"))
    denial = run_cli(selected_socket, "press", selected["Apply"], accepted=False)
    assert "outside the approved window" in denial["error"], denial
    assert read_state()[SELECTED]["presses"] == 1

    fixture.send_signal(signal.SIGWINCH)
    until(read_state, lambda value: value.get("duplicate_title"))
    duplicate_socket = scratch / "duplicate.sock"
    duplicate = subprocess.run(
        [CLI, "serve", "--pid", str(fixture.pid), "--title", SELECTED, "--socket", str(duplicate_socket)],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )
    assert duplicate.returncode == 1 and "found 2" in duplicate.stderr, duplicate
    assert not duplicate_socket.exists()

    fixture.send_signal(signal.SIGUSR1)
    until(read_state, lambda value: value[SELECTED]["closed"])
    run_cli(selected_socket, "press", selected["Apply"], accepted=False)
    run_cli(selected_socket, "list", accepted=False)
    assert read_state()[OTHER]["presses"] == 0

    for broker in brokers:
        stop(broker)
    assert not selected_socket.exists() and not other_socket.exists()
    print("VOXL_WINDOW_SCOPE_TEST_COMPLETE", flush=True)
