"""Window-privacy and lifecycle checks with a fresh pair of private Xvfb servers."""

from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import select
import subprocess
import tempfile
import time


BUILD = Path(__file__).resolve().parents[1] / "build"
FIXTURE = BUILD / "capture_fixture"
CAPTURE = BUILD / "voxl-window-capture"
RED = "dd1122"
GREEN = "22cc33"
BLACK = "000000"


def eventually(call, why):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if call():
            return
        time.sleep(0.04)
    raise AssertionError(why)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def xvfb(stack, runtime, display, size):
    cookie = runtime / f"authority-{display}"
    cookie.touch(mode=0o600)
    subprocess.run(
        ["xauth", "-f", str(cookie), "add", f":{display}",
         "MIT-MAGIC-COOKIE-1", secrets.token_hex(16)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
    )
    env = dict(os.environ, DISPLAY=f":{display}", XAUTHORITY=str(cookie))
    proc = subprocess.Popen(
        ["Xvfb", env["DISPLAY"], "-screen", "0", size, "-auth",
         str(cookie), "-nolisten", "tcp", "-shmem"],
        env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    stack.callback(stop, proc)
    eventually(
        lambda: proc.poll() is None and subprocess.run(
            ["xdpyinfo"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1,
        ).returncode == 0,
        f"private display :{display} failed to start",
    )
    return env


def get_line(proc, why):
    assert select.select([proc.stdout], [], [], 5)[0], why
    line = proc.stdout.readline().strip()
    assert line, why
    return line


def pixel(env, x, y):
    return subprocess.check_output([FIXTURE, str(x), str(y)], env=env, text=True,
                                   stdin=subprocess.DEVNULL, timeout=2).strip()


def command(proc, value):
    proc.stdin.write(value + "\n")
    proc.stdin.flush()
    assert get_line(proc, value) == "OK"


def absent(number):
    return not Path(f"/tmp/.X{number}-lock").exists() and not Path(
        f"/tmp/.X11-unix/X{number}"
    ).exists()


def start_bridge(stack, target, source, preview):
    bridge = stack.enter_context(subprocess.Popen(
        [CAPTURE, target, preview["DISPLAY"], preview["XAUTHORITY"], "20"],
        env=source, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1,
    ))
    stack.callback(stop, bridge)
    assert get_line(bridge, "capture startup") == "VOXL_WINDOW_CAPTURE_READY"
    return bridge


def main():
    free = (n for n in range(230, 280) if absent(n))
    source_number, preview_number = next(free), next(free)
    with tempfile.TemporaryDirectory(prefix="voxl-window-fixture-") as directory, ExitStack() as stack:
        runtime = Path(directory)
        source = xvfb(stack, runtime, source_number, "480x320x24")
        preview = xvfb(stack, runtime, preview_number, "200x120x24")
        fixture = stack.enter_context(subprocess.Popen(
            [FIXTURE], env=source, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1,
        ))
        stack.callback(stop, fixture)
        ready, root, target, desktop, dock, overlay = get_line(fixture, "fixture startup").split()
        assert ready == "READY"
        for unsafe in (root, desktop, dock, overlay):
            reject = subprocess.run(
                [CAPTURE, unsafe, preview["DISPLAY"], preview["XAUTHORITY"]], env=source,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
            )
            assert reject.returncode != 0 and "pin a source window" in reject.stderr, reject
        same = subprocess.run(
            [CAPTURE, target, source["DISPLAY"], source["XAUTHORITY"]], env=source,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=3,
        )
        assert same.returncode != 0, same
        bridge = start_bridge(stack, target, source, preview)
        assert pixel(source, 80, 60) == RED
        assert pixel(preview, 100, 60) == RED
        assert pixel(preview, 0, 0) == BLACK
        command(fixture, "cover")
        eventually(lambda: pixel(source, 80, 60) == GREEN, "occluder did not cover target")
        time.sleep(0.2)
        assert pixel(preview, 100, 60) == RED, "occluder leaked into stream"
        command(fixture, "unmap")
        eventually(lambda: pixel(preview, 100, 60) == BLACK, "unmapped target stayed visible")
        command(fixture, "map")
        eventually(lambda: pixel(preview, 100, 60) == RED, "remapped target did not resume")
        command(fixture, "resize")
        eventually(lambda: pixel(preview, 3, 60) == RED, "resized target did not scale")
        assert pixel(preview, 3, 3) == BLACK, "resize did not preserve black margins"
        command(fixture, "desktop")
        assert bridge.wait(timeout=4) != 0, "capture stayed attached to a desktop surface"
        eventually(lambda: pixel(preview, 100, 60) == BLACK, "desktop type did not revoke preview")
        command(fixture, "normal")
        bridge = start_bridge(stack, target, source, preview)
        command(fixture, "destroy")
        assert bridge.wait(timeout=4) != 0, "capture stayed attached after target was destroyed"
        command(fixture, "decoy")
        eventually(lambda: pixel(preview, 100, 60) == BLACK, "preview did not fail closed")
    assert absent(source_number) and absent(preview_number), "private displays were not cleaned up"
    print("VOXL_WINDOW_CAPTURE_TEST_COMPLETE")
    print("Root, desktop, dock, override-redirect and same-display requests rejected.")
    print("Occluder excluded. Unmap blanked, remap and resize recovered.")
    print("Desktop type change and destruction left black output. Both Xvfb servers cleaned up.")


if __name__ == "__main__":
    main()
