"""Voitta Browser built in: an MCP Servers entry of kind "voitta_browser", served by this process.

Each Claude Code window is its own agent in the browser: its own connection to Voitta Browser's native host, its own
control, its own tabs and its own tab group. The tools are Voitta Browser's own (voitta_browser.tools, no MCP code);
this module registers them under the entry's prefix and sends each call to the calling window's agent.

    window (x-voitta-claude-window header; else the MCP session)
        └─ Agent: a voitta_browser Link + build_tools(link)      made at the window's first browser call
              labelled "<project folder>", else "<MCP client name>"; neither = refused
              (Chrome shows it as the tab group "Voitta · <label>")
              closed when its window's process exits or none of its MCP sessions is left (no idle timer)

Chrome reaches the agents through Voitta Browser's native host, which is this app's own binary
(`Voitta Desktop --browser-host`, registered by Install in Voitta Browser…). Nothing is registered at start: every
first call of a window checks the registration and, when it is not this app's, refuses with what is wrong and how to
fix it (docs/13 in voitta-browser: one owner per Mac, mismatches refused).
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import re
import subprocess
import sys
import weakref
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("voitta-desktop.browser")

KIND = "voitta_browser"
EXTENSION_ID = "jfhcbgegaoolcjpfahjfohajiejmpblh"    # Voitta Browser's fixed ID (its manifest key)
LABEL_MAX = 48
SWEEP_S = 60


class NotSetUp(Exception):
    """Voitta Browser on this Mac is not set up for this app; the message says what is wrong and how to fix it."""


# ---------------------------------------------------------------------------------------------------- the app
def this_app() -> Path | None:
    """The Voitta Desktop .app this process runs from; None when it runs from source."""
    for p in (Path(sys.argv[0]).resolve(), Path(sys.executable).resolve()):
        for parent in p.parents:
            if parent.suffix == ".app" and (parent / "Contents" / "MacOS" / parent.stem).exists():
                return parent
    return None


def setup_problem(app: Path | None) -> str | None:
    """None when Chrome starts `app` as Voitta Browser's native host; otherwise what is wrong, with the fix."""
    from voitta_browser import install as vb
    if app is None:
        return ("Voitta Desktop runs from source, so Chrome cannot start it as Voitta Browser's native host: "
                "run the app (Voitta Desktop.app)")
    owner = vb.owner()
    if owner is None:
        return "Voitta Browser is not set up on this Mac: Voitta Desktop menu → Voitta Browser… → Install"
    if owner["by"] != vb.OWNER_DESKTOP:
        return (f"Voitta Browser on this Mac is installed by {owner['by']} (the kvm.voitta.ai install). Remove it "
                "first (`voitta-browser uninstall`), then Voitta Desktop menu → Voitta Browser… → Install")
    if Path(owner.get("app", "")) != app:
        return (f"Voitta Browser is set up for another copy of Voitta Desktop ({owner.get('app')}), not this one "
                f"({app}): Voitta Desktop menu → Voitta Browser… → Install")
    bad = [row for row in vb.doctor() if row[1] is False and row[0] in ("Host manifest", "Extension IDs allowed")]
    if bad:
        return ("Chrome's registration of Voitta Browser is incomplete (" + "; ".join(f"{r[0]}: {r[2]}" for r in bad)
                + "): Voitta Desktop menu → Voitta Browser… → Install")
    return None


def install_native_host(app: Path) -> list[Path]:
    """The user's Install: register this app's binary as Voitta Browser's native host for Chrome. Raises
    voitta_browser.install.OwnerConflict when the kvm.voitta.ai install owns this Mac."""
    from voitta_browser.install import install
    return install([EXTENSION_ID], desktop_app=str(app))


# ---------------------------------------------------------------------------------------------------- agents
def _project_of(window: str | None) -> str | None:
    """The folder a Claude Code window runs in, from its window id "<pid>@<start>"; None when there is none."""
    if not window or "@" not in window or not window.split("@", 1)[0].isdigit():
        return None
    pid = window.split("@", 1)[0]
    try:
        out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", pid, "-Fn"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("browser: cannot read the working folder of window %s: %s", window, exc)
        return None
    path = next((line[1:] for line in out.splitlines() if line.startswith("n/")), "")
    return os.path.basename(path.rstrip("/")) or None


def _window_alive(key: str) -> bool:
    """False when the key is a Claude Code window id "<pid>@<start>" whose process has exited; True otherwise."""
    pid = key.split("@", 1)[0]
    if "@" not in key or not pid.isdigit():
        return True
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:                     # it exists, under another user
        return True
    return True


def label_for(project: str | None, client: str | None, taken: set[str]) -> str:
    """"<project>" or "<client>", numbered when taken. Raises ValueError with neither: an agent nobody can tell
    apart in the browser's panel is not made. Voitta Browser titles the agent's tab group "Voitta · <label>"."""
    base = re.sub(r"[^\w .@-]", "", project or client or "")[:LABEL_MAX - 6].strip()
    if not base:
        raise ValueError("this MCP client sends neither a Claude Code window id nor a client name, so its agent "
                         "could not be told apart in Voitta Browser's panel")
    label, n = base, 2
    while label in taken:
        label, n = f"{base} ({n})", n + 1
    return label


@dataclass(eq=False)
class Agent:
    key: str
    label: str
    link: object
    tools: dict                          # tool name -> async function bound to this agent's link
    sessions: weakref.WeakSet = field(default_factory=weakref.WeakSet)


class Agents:
    """One Agent per Claude Code window (or MCP session), made at its first browser call."""

    def __init__(self, profile: str | None = None, app: Path | None = None):
        self.profile = profile
        self.app = app
        self._agents: dict[str, Agent] = {}
        self._lock = asyncio.Lock()
        self._sweeper: asyncio.Task | None = None

    async def get(self, key: str, project: str | None, client: str | None, session) -> Agent:
        """Raises NotSetUp or ValueError (no label) before an agent is made."""
        async with self._lock:
            a = self._agents.get(key)
            if a is None:
                problem = setup_problem(self.app)
                if problem:
                    raise NotSetUp(problem)
                from voitta_browser.link import Link
                from voitta_browser.tools import build_tools
                label = label_for(project, client, {x.label for x in self._agents.values()})
                link = Link(profile=self.profile, client={"label": label, "program": "Voitta Desktop"})
                a = Agent(key, label, link, {f.__name__: f for f in build_tools(link)})
                self._agents[key] = a
                log.info("browser: agent %r for %s", label, key)
                if self._sweeper is None or self._sweeper.done():
                    self._sweeper = asyncio.get_running_loop().create_task(self._sweep_forever())
            if session is not None:
                a.sessions.add(session)
            return a

    async def forget(self, key: str) -> None:
        """Close an agent: its control ends and its connection to the host closes."""
        async with self._lock:
            a = self._agents.pop(key, None)
        if a is not None:
            log.info("browser: agent %r closed", a.label)
            await a.link.close()

    async def close_all(self) -> None:
        for key in list(self._agents):
            await self.forget(key)

    async def sweep(self) -> None:
        """Close the agents whose Claude Code window has exited, or none of whose MCP sessions is left."""
        for key, a in list(self._agents.items()):
            if not _window_alive(key) or not list(a.sessions):
                await self.forget(key)

    async def _sweep_forever(self) -> None:
        while self._agents:
            await asyncio.sleep(SWEEP_S)
            await self.sweep()

    def labels(self) -> list[str]:
        return sorted(a.label for a in self._agents.values())


def _caller():
    """(agent key, project folder, client name, MCP session) of the tool call being served."""
    from fastmcp.server.dependencies import get_context
    from .server import _window_from_request
    ctx = get_context()
    window = _window_from_request()
    params = getattr(ctx.session, "client_params", None)
    client = params.clientInfo.name if params and params.clientInfo else None
    return (window or ctx.session_id), _project_of(window), client, ctx.session


def _to_fastmcp(out):
    """A tool's result in fastmcp terms: voitta_browser's Picture becomes fastmcp's Image."""
    from fastmcp.utilities.types import Image
    from voitta_browser.tools import Picture
    if isinstance(out, list):
        return [Image(data=x.data, format=x.format) if isinstance(x, Picture) else x for x in out]
    return out


# ---------------------------------------------------------------------------------------------------- the entry
class BuiltinBrowser:
    """The entry's backend, with the interface Desktop's other backends have (the Settings tool tree, the LLM tools
    status popup, Refresh, the instructions): this one's tools and instructions are known without a connection."""

    def __init__(self, server_entry: dict, app_ref, agents: Agents):
        self._prefix = (server_entry.get("prefix") or "").strip()
        self._entry = server_entry
        self._app_ref = app_ref
        self.agents = agents
        self._names: list[str] = []
        self._last_refresh_error: str | None = setup_problem(agents.app)

    def mount(self, server) -> list[str]:
        """Register the tools on `server` under the entry's prefix; each call goes to the caller's agent."""
        from voitta_browser.link import Link
        from voitta_browser.tools import INSTRUCTIONS, build_tools
        agents = self.agents
        template = build_tools(Link(client={"label": "template"}))    # names, signatures, docstrings: the same for all
        for f in template:
            name = f.__name__

            async def call(*args, __name=name, **kwargs):
                key, project, client, session = _caller()
                try:
                    agent = await agents.get(key, project, client, session)
                except (NotSetUp, ValueError) as exc:
                    return f"failed: {exc}"
                return _to_fastmcp(await agent.tools[__name](*args, **kwargs))

            functools.update_wrapper(call, f)
            call.__signature__ = inspect.signature(f)
            server.tool(name=f"{self._prefix}_{name}", description=inspect.cleandoc(f.__doc__ or ""))(call)
            self._names.append(f"{self._prefix}_{name}")
        self._app_ref._mcp_tools[self._prefix] = sorted(self._names)
        self._app_ref._mcp_upstream_instructions[self._prefix] = INSTRUCTIONS.strip()
        return self._names

    # the interface of mcpproxy.resilient.ResilientFastMCPProxy that Desktop's UI uses
    def peek_cached(self) -> int:
        return len(self._names)

    def peek_cached_names(self, prefix: str = "") -> list[str]:
        return sorted(self._names)

    async def force_refresh(self) -> tuple[bool, int, str | None]:
        self._last_refresh_error = setup_problem(self.agents.app)
        return self._last_refresh_error is None, len(self._names), self._last_refresh_error

    async def fetch_upstream_instructions(self) -> str:
        return self._app_ref._mcp_upstream_instructions[self._prefix]
