"""Verify privacy, actions and revocation via a real local Voxl stream."""

import argparse
import asyncio
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import select
import socket
import subprocess
import sys
import tempfile
import time

import av
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HELPERS = runpy.run_path(str(ROOT / "voxl-share-window"))


def line(process, seconds):
    readable, _, _ = select.select([process.stdout], [], [], seconds)
    if not readable:
        raise RuntimeError(f"process {process.pid} did not report readiness")
    return process.stdout.readline()


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_for_color(port, auth, expected):
    host = f"127.0.0.1:{port}"
    url = f"ws://{host}/ws"
    origin = f"http://{host}"
    try:
        async with connect(url, origin=origin, proxy=None, open_timeout=4):
            raise AssertionError("unauthenticated WebSocket connected")
    except InvalidStatus as error:
        assert error.response.status_code == 401

    async with connect(url, origin=origin, proxy=None, open_timeout=4,
                       additional_headers={"Authorization": auth}) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=4))
        assert hello["t"] == "hello" and hello["readOnly"]
        assert not hello["audio"] and not hello["files"]["upload"] and not hello["files"]["download"]
        assert (hello["w"], hello["h"]) == (480, 320)
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1
        await ws.send("v,1")
        async with asyncio.timeout(5):
            while True:
                msg = await ws.recv()
                if isinstance(msg, str):
                    event = json.loads(msg)
                    if event["t"] == "ping":
                        await ws.send(f"po,{event['s']}")
                    continue
                if msg[0] != 1:
                    continue
                frames = decoder.decode(av.Packet(msg[16:]))
                if not frames:
                    continue
                await ws.send(f"a,{int.from_bytes(msg[2:6], 'big')}")
                frame = frames[0]
                u, v = frame.planes[1:3]
                if expected(bytes(u)[40 * u.line_size + 100], bytes(v)[40 * v.line_size + 100]):
                    return


def run(view_only, voxl, system_python):
    with ExitStack() as stack:
        runtime = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="voxl-window-test-")))
        log = stack.enter_context((runtime / "lab.log").open("w+"))
        window = HELPERS["Window"]("0x0", 800, 600, None, None)
        source_env, _display = HELPERS["start_display"](stack, runtime, window, log)
        source_env.update(GTK_A11Y="always", NO_AT_BRIDGE="0", GIO_USE_VFS="local")
        fixture = subprocess.Popen([system_python, str(ROOT / "tests/fixture.py"), str(runtime)],
                                   env=source_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=log, text=True)
        stack.callback(HELPERS["stop"], fixture)
        stack.callback(fixture.stdout.close)
        windows = json.loads(line(fixture, 8))
        # Do not let advisory X11 properties choose the accessibility target.
        subprocess.run(["xprop", "-id", hex(windows["target"]), "-f", "_NET_WM_PID", "32c",
                        "-set", "_NET_WM_PID", "1"], env=source_env, check=True, timeout=4,
                       stdin=subprocess.DEVNULL)

        share_port = available_port()
        command = [str(ROOT / "voxl-share-window"), "--window", hex(windows["target"]),
                   "--port", str(share_port), "--voxl", voxl, "--actions-python", system_python]
        if view_only:
            command.append("--view-only")
        else:
            # Two X11 windows can share a title even when GTK exposes unique
            # accessibility names. That is insufficient to bind a window safely.
            rename_other = ["xprop", "-id", hex(windows["other"]), "-f", "_NET_WM_NAME", "8u",
                            "-set", "_NET_WM_NAME"]
            subprocess.run(rename_other + ["Voxl target fixture"], env=source_env,
                           check=True, timeout=4, stdin=subprocess.DEVNULL)
            with subprocess.Popen(command, env=source_env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as duplicate:
                try:
                    _, error = duplicate.communicate(timeout=8)
                finally:
                    HELPERS["stop"](duplicate)
                assert duplicate.returncode == 1 and "uniquely titled top-level window" in error, error
            subprocess.run(rename_other + ["Voxl occluder fixture"], env=source_env,
                           check=True, timeout=4, stdin=subprocess.DEVNULL)
        share = subprocess.Popen(command, env=source_env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=log, text=True)
        stack.callback(HELPERS["stop"], share)
        stack.callback(share.stdout.close)
        response = line(share, 20)
        if not response.startswith("VOXL_WINDOW_SHARE_READY "):
            log.seek(0)
            raise RuntimeError(f"Window share failed during fixture startup\n{log.read()[-2400:]}")
        info = json.loads(response.split(" ", 1)[1])
        password_file = Path(info["password_file"])
        assert (password_file.stat().st_mode & 0o777) == 0o600
        password = password_file.read_text(encoding="ascii").strip()
        auth = "Basic " + base64.b64encode(f"share:{password}".encode("ascii")).decode("ascii")
        assert HELPERS["status"](share_port) == 401
        assert HELPERS["status"](share_port, auth) == 200
        asyncio.run(wait_for_color(share_port, auth, lambda u, v: v > 170 and u < 135))
        print("Only the red target was visible in the authenticated, read-only H.264 share.", flush=True)

        if view_only:
            assert info["actions_socket"] is None
        else:
            argv = [system_python, str(ROOT / "voxl-window"), "--socket", info["actions_socket"]]

            def command(*args, expected=0):
                result = subprocess.run(argv + list(args), text=True, capture_output=True, timeout=8,
                                        stdin=subprocess.DEVNULL)
                assert result.returncode == expected, result.stderr
                return json.loads(result.stdout)

            controls = command("list")["controls"]
            assert not any(control["name"].startswith("Other") for control in controls)
            button = next(control["handle"] for control in controls if control["name"] == "Target action")
            entry = next(control["handle"] for control in controls if control["name"] == "Target text")
            assert command("press", "0" * 24, expected=1)["ok"] is False
            assert command("set-text", entry, "test text")["ok"]
            assert command("press", button)["ok"]
            # GTK may acknowledge a semantic action before running its callback.
            for _ in range(100):
                state = json.loads((runtime / "state.json").read_text())
                actual = (state["target_presses"], state["target_text"], state["other_presses"])
                if actual == (1, "test text", 0):
                    break
                time.sleep(0.025)
            else:
                raise AssertionError(f"unexpected fixture action result: {actual}")
            asyncio.run(wait_for_color(share_port, auth, lambda u, v: u < 120 and v < 115))
            print("Scoped actions updated the selected window and its video. The other window received no action.", flush=True)

        (runtime / "close-target").touch()
        assert line(share, 10).strip() == "VOXL_WINDOW_SHARE_ENDED"
        assert share.wait(timeout=10) == 0
        assert not password_file.exists()
        assert HELPERS["status"](share_port, auth) is None
        if info["actions_socket"]:
            assert not Path(info["actions_socket"]).exists()
        assert fixture.poll() is None
        print("Closing the target revoked the viewer and removed private session files.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--view-only", action="store_true")
    parser.add_argument("--voxl", default="voxl")
    parser.add_argument("--system-python", default="/usr/bin/python3", help="Python with GTK bindings")
    args = parser.parse_args()
    run(args.view_only, args.voxl, args.system_python)
