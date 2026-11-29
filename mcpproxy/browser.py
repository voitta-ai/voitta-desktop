"""Voitta Browser built in: the browser tools served by this process, with no separate MCP process.

Each Claude Code window is its own agent in the browser: its own connection to Voitta Browser's native host, its own
control, its own tabs and its own blue tab group, labelled "Desktop · <project>" (the window's working folder). The
tools are Voitta Browser's own (voitta_browser.tools, no MCP code); this module only registers them on this proxy's
FastMCP server and sends each call to the calling window's set.

    window (x-voitta-claude-window header, else the MCP session id)
        └─ Agent: a voitta_browser Link + build_tools(link)   created at its first browser call
              closed when its MCP session ends (Agents.forget) or after IDLE_S without a call

The alternative, Voitta Browser as an external process (a "Voitta Browser Local" subprocess server running
`voitta-browser mcp`), still works; Settings → Voitta Browser chooses between the two.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("voitta-desktop.browser")

PREFIX = "web"                       # tool names: web_browser_status, web_browser_snapshot, ...
IDLE_S = 30 * 60                     # an agent's connection closes after half an hour without a browser call
LABEL_MAX = 48


def _project_of(window: str | None) -> str | None:
    """The folder name a Claude Code window runs in, from its window id "<pid>@<start>"; None if unknown."""
    if not window or "@" not in window:
        return None
    pid = window.split("@", 1)[0]
    if not pid.isdigit():
        return None
    try:
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", pid, "-Fn"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    path = next((l[1:] for l in out.splitlines() if l.startswith("n/")), "")
    return os.path.basename(path.rstrip("/")) or None


def label_for(window: str | None, session_id: str | None, taken: set[str]) -> str:
    """A label people can tell apart in the browser's panel: "Desktop · <project>", numbered if two windows share
    a project. Only letters, digits and a few signs: it also names the tab group."""
    base = _project_of(window) or (f"session {session_id[:6]}" if session_id else "Desktop")
    base = re.sub(r"[^\w .@-]", "", base)[:LABEL_MAX - 12].strip() or "Desktop"
    label, n = f"Desktop · {base}", 2
    while label in taken:
        label, n = f"Desktop · {base} ({n})", n + 1
    return label


@dataclass
class Agent:
    key: str
    label: str
    link: object
    tools: dict                         # tool name -> async function bound to this agent's link
    last_call: float = field(default_factory=time.monotonic)


class Agents:
    """One Agent per Claude Code window, made at its first browser call."""

    def __init__(self, profile: str | None = None, alive=None):
        """alive(key) -> bool: does the window or session behind this agent still have an MCP connection? (The tool
        gate tracks Claude Code windows' sessions weakly; a window whose sessions are all gone has closed.)"""
        self.profile = profile
        self._alive = alive
        self._agents: dict[str, Agent] = {}
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    async def get(self, key: str, window: str | None, session_id: str | None) -> Agent:
        async with self._lock:
            a = self._agents.get(key)
            if a is None:
                from voitta_browser.link import Link
                from voitta_browser.tools import build_tools
                label = label_for(window, session_id, {x.label for x in self._agents.values()})
                link = Link(profile=self.profile, client={"label": label, "program": "Voitta Desktop"})
                a = Agent(key, label, link, {f.__name__: f for f in build_tools(link)})
                self._agents[key] = a
                log.info("browser: agent %r for %s", label, key)
                if self._reaper is None or self._reaper.done():
                    self._reaper = asyncio.get_running_loop().create_task(self._reap())
            a.last_call = time.monotonic()
            return a

    async def forget(self, key: str) -> None:
        """The window's MCP session ended: its agent's control ends and its connection closes."""
        async with self._lock:
            a = self._agents.pop(key, None)
        if a is not None:
            log.info("browser: agent %r closed", a.label)
            try:
                await a.link.close()
            except Exception as exc:                      # the host may be gone already
                log.debug("browser: closing %r: %s", a.label, exc)

    async def close_all(self) -> None:
        for key in list(self._agents):
            await self.forget(key)

    async def _reap(self) -> None:
        while self._agents:
            await asyncio.sleep(60)
            await self.sweep()

    async def sweep(self, now: float | None = None) -> None:
        """Close agents whose window has closed (after a minute without a call) or that were idle for IDLE_S."""
        now = time.monotonic() if now is None else now
        for key, a in list(self._agents.items()):
            gone = self._alive is not None and now - a.last_call > 60 and not self._alive(key)
            if gone or now - a.last_call > IDLE_S:
                await self.forget(key)

    def labels(self) -> list[str]:
        return sorted(a.label for a in self._agents.values())


def _caller() -> tuple[str, str | None, str | None]:
    """(agent key, window id, MCP session id) of the request being served."""
    from .server import _window_from_request
    window = _window_from_request()
    session_id = None
    try:
        from fastmcp.server.dependencies import get_context
        session_id = get_context().session_id
    except Exception:
        pass
    return (window or session_id or "default"), window, session_id


def _to_fastmcp(out):
    """A tool's result in fastmcp terms: voitta_browser's Picture becomes fastmcp's Image."""
    from fastmcp.utilities.types import Image
    from voitta_browser.tools import Picture
    if isinstance(out, list):
        return [Image(data=x.data, format=x.format) if isinstance(x, Picture) else x for x in out]
    return out


def mount(server, agents: Agents) -> list[str]:
    """Register the browser tools on `server` (prefix web_), each sending its call to the caller's agent. Returns
    the registered names."""
    from voitta_browser.link import Link
    from voitta_browser.tools import INSTRUCTIONS, build_tools

    # The definitions come from one throw-away set: names, signatures and docstrings are the same for every agent.
    template = build_tools(Link(client={"label": "template"}))
    names = []
    for f in template:
        name = f.__name__

        async def call(*args, __name=name, **kwargs):
            key, window, session_id = _caller()
            agent = await agents.get(key, window, session_id)
            return _to_fastmcp(await agent.tools[__name](*args, **kwargs))

        functools.update_wrapper(call, f)
        call.__signature__ = inspect.signature(f)
        server.tool(name=f"{PREFIX}_{name}", description=inspect.cleandoc(f.__doc__ or ""))(call)
        names.append(f"{PREFIX}_{name}")
    server._voitta_browser_instructions = INSTRUCTIONS
    return names


DEV_EXTENSION_ID = "jfhcbgegaoolcjpfahjfohajiejmpblh"   # the extension's fixed ID (its manifest key)


def register_native_host(log=log) -> str | None:
    """When built in and running from the .app: make Chrome start this app's own binary as Voitta Browser's native
    host (`Voitta Desktop --browser-host`). Writes the same manifest `voitta-browser install` writes, so whichever ran
    last decides; doctor shows which. Returns what was done, for the log; never raises."""
    import sys
    exe = sys.executable if getattr(sys, "frozen", False) else None
    app = None
    # A briefcase bundle runs .../Voitta Desktop.app/Contents/MacOS/Voitta Desktop; its Python is inside the bundle.
    for p in [Path(sys.argv[0]).resolve(), Path(sys.executable).resolve()]:
        for parent in p.parents:
            if parent.suffix == ".app":
                app = parent
                break
        if app:
            break
    if app is None or not (app / "Contents" / "MacOS" / app.stem).exists():
        return "not from an app bundle: native host left as it is"
    try:
        from voitta_browser.install import install
        from voitta_browser.paths import config
        ids = config().get("extension_ids") or [DEV_EXTENSION_ID]
        written = install(ids, desktop_app=str(app))
        return f"native host: {app.name} for {len(ids)} extension id(s), {len(written)} manifest(s)"
    except Exception as exc:
        log.warning("browser: could not register the native host: %s", exc)
        return f"native host not registered: {exc}"
