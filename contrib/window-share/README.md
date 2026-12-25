# Single-window sharing on Linux X11

Share a selected X11 window in a read-only Voxl viewer. An optional local CLI lists accessible controls in that window and can press buttons or replace editable text.

## Setup

Build or install `voxl` as described in the [main README](../../README.md). The window-share tools require Python 3.10 or later, a C compiler, `make`, `pkg-config`, X11 and XComposite development headers, Xvfb, `xauth`, `xwininfo`, `xprop`, and `xdpyinfo`. Window actions also use PyGObject, AT-SPI, the desktop accessibility bus, and the X-Resource extension through `libxcb-res`.

On Debian and Ubuntu, the helper build packages include `build-essential`, `pkg-config`, `libx11-dev`, and `libxcomposite-dev`. Runtime packages include `xvfb`, `xauth`, `x11-utils`, `python3`, `python3-gi`, `gir1.2-atspi-2.0`, `at-spi2-core`, and `libxcb-res0`.

```sh
make -C contrib/window-share
./contrib/window-share/voxl-share-window
```

Run the launcher inside the X11 desktop that owns the window and click the window to share. The launcher prints a loopback viewer URL, a password-file path, and the path to the local action socket. Sign in to the viewer as `share` using the password from that file. The viewer password is generated for each share.

Use `--voxl /path/to/voxl` if the binary is outside `PATH`, `--port` to choose a different loopback port, or `--view-only` for apps without supported accessibility controls. `--actions-python` selects the interpreter with PyGObject if the default `python3` is in a virtual environment. For another device, forward the port over SSH or use an HTTPS reverse proxy. Use `--allowed-host` for the proxy's exact hostname. Closing the selected window or stopping the launcher ends the share.

## Agent actions

Use the socket path from the current share and the control handles returned by `list`.

```sh
./contrib/window-share/voxl-window --socket "$action_socket" list
./contrib/window-share/voxl-window --socket "$action_socket" press "$control_handle"
./contrib/window-share/voxl-window --socket "$action_socket" set-text "$field_handle" 'Example text'
```

The action broker verifies the X11 client's owning process and binds to a unique matching top-level AT-SPI window. Each action checks the control's current ancestry. A detached control or a separate dialog is outside the scope. The selected app determines what its supported controls do.

The capture helper reads the selected window's XComposite pixmap, so an unrelated window covering it stays out of the stream. It renders into a dedicated Xvfb display, which Voxl serves with read-only viewer controls and audio, clipboard, and file transfer disabled. Keep the viewer password and action socket private. To limit an agent to the share, give its isolated runtime access to those endpoints and keep full-desktop credentials, the source display, and the desktop D-Bus session outside that runtime. Native Wayland windows require a different capture backend.

## Tests

The capture test uses two synthetic X11 windows and verifies occlusion, unmap, resize, and revocation. The action fixture also needs an isolated D-Bus session, GTK 3 Python bindings, and `xfwm4`.

```sh
make -C contrib/window-share check-capture
dbus-run-session -- xvfb-run -a -s '-screen 0 900x600x24 -nolisten tcp' \
  python3 contrib/window-share/tests/test_action_scope.py
```

The combined test needs a Python environment with `av` and `websockets` 15 or later. It checks authenticated H.264, overlapping windows, scoped actions, and cleanup with two synthetic GTK windows. Pass `--voxl /path/to/voxl` when needed and `--system-python` to select the interpreter that has GTK bindings.

```sh
dbus-run-session -- python3 contrib/window-share/tests/check_share.py
```
