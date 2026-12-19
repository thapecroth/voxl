"""Read an X11 window's local owner PID from the X-Resource extension."""

from ctypes import (
    CDLL, POINTER, Structure, byref, c_char_p, c_int, c_uint, c_uint32, c_void_p,
)
from functools import lru_cache


# These wire-facing types match xcb/xproto.h and xcb/res.h. XCB reports bad or
# stale windows as request errors without installing a process-wide handler.
class Cookie(Structure):
    _fields_ = [("sequence", c_uint)]


class ClientIdSpec(Structure):
    _fields_ = [("client", c_uint32), ("mask", c_uint32)]


class ClientIdValue(Structure):
    _fields_ = [("spec", ClientIdSpec), ("length", c_uint32)]


class ClientIdIterator(Structure):
    _fields_ = [("data", POINTER(ClientIdValue)), ("rem", c_int), ("index", c_int)]


LOCAL_CLIENT_PID = 2


def signature(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments


@lru_cache(maxsize=1)
def libraries():
    xcb = CDLL("libxcb.so.1")
    xres = CDLL("libxcb-res.so.0")
    libc = CDLL(None)
    signature(xcb, "xcb_connect", c_void_p, c_char_p, POINTER(c_int))
    signature(xcb, "xcb_connection_has_error", c_int, c_void_p)
    signature(xcb, "xcb_disconnect", None, c_void_p)
    signature(xcb, "xcb_query_tree", Cookie, c_void_p, c_uint32)
    signature(xcb, "xcb_query_tree_reply", c_void_p, c_void_p, Cookie, POINTER(c_void_p))
    signature(xres, "xcb_res_query_client_ids", Cookie, c_void_p, c_uint32, POINTER(ClientIdSpec))
    signature(xres, "xcb_res_query_client_ids_reply", c_void_p, c_void_p, Cookie, POINTER(c_void_p))
    signature(xres, "xcb_res_query_client_ids_ids_iterator", ClientIdIterator, c_void_p)
    signature(xres, "xcb_res_client_id_value_value_length", c_int, POINTER(ClientIdValue))
    signature(xres, "xcb_res_client_id_value_value", POINTER(c_uint32), POINTER(ClientIdValue))
    signature(libc, "free", None, c_void_p)
    return xcb, xres, libc


def owner_pid(xid: int) -> int | None:
    """Return the actual local X client PID, or None if it cannot be verified."""
    if not isinstance(xid, int) or not 0 < xid <= 0xFFFFFFFF:
        return None
    try:
        xcb, xres, libc = libraries()
    except (OSError, AttributeError):
        return None

    connection = xcb.xcb_connect(None, None)
    if not connection:
        return None
    try:
        if xcb.xcb_connection_has_error(connection):
            return None
        error = c_void_p()
        tree = xcb.xcb_query_tree_reply(connection, xcb.xcb_query_tree(connection, xid), byref(error))
        live_window = tree and not error.value
        libc.free(error)
        libc.free(tree)
        if not live_window:
            return None

        spec = ClientIdSpec(xid, LOCAL_CLIENT_PID)
        error = c_void_p()
        reply = xres.xcb_res_query_client_ids_reply(
            connection, xres.xcb_res_query_client_ids(connection, 1, byref(spec)), byref(error),
        )
        try:
            if not reply or error.value:
                return None
            ids = xres.xcb_res_query_client_ids_ids_iterator(reply)
            if ids.rem != 1 or not ids.data or ids.data.contents.spec.mask != LOCAL_CLIENT_PID:
                return None
            if xres.xcb_res_client_id_value_value_length(ids.data) != 1:
                return None
            pid = xres.xcb_res_client_id_value_value(ids.data)[0]
            return pid if 0 < pid <= 0x7FFFFFFF else None
        finally:
            libc.free(error)
            libc.free(reply)
    finally:
        xcb.xcb_disconnect(connection)
