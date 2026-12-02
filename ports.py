"""Ports this app listens on, or launches servers on: never swapped, never taken from someone else.

Claude Code's settings and MCP entry name the proxy ports, and the proxy connects to each local MCP server on the
port its config names, so a port that moved would quietly break whatever points at it. A busy port is reported, with
what to do; it is never replaced by another one, and a process holding it is never killed unless it is one this app
started itself (see mcp_lifecycle.py).
"""

from __future__ import annotations

import socket


def port_is_free(port: int) -> bool:
    """True if 127.0.0.1:<port> can be listened on now. A socket a previous run left in TIME_WAIT does not count as
    busy (SO_REUSEADDR), so relaunching right after a quit works; a live listener does."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def busy_port_message(label: str, port: int, where: str) -> str:
    """What to tell the person when one of the app's own ports is busy."""
    return (f"{label} port {port} is already in use by another process, most likely another copy of Voitta Desktop. "
            f"Quit it and start again, or set a different port ({where}).")
