"""Keep an idle conversation's prompt cache alive. Sends requests of its own.

Claude Code's one-hour cache entries expire an hour after the last request that
used them. The next message then writes the whole prompt again, at 2x the input
price per token. Reading it costs 0.05x on current Opus and Sonnet models, and
a read restarts the hour. So while an interactive conversation is idle, this
re-sends its last request with ``max_tokens`` 0 (nothing is generated) every 55
minutes, at most MAX_PINGS times.

Those requests use the person's own login and count on their bill, also when
they never come back. It is therefore off by default, and stops for a
conversation when:

  - no open Claude Code window has it (or that can't be told)
  - the last request was a while ago and the entry has expired (the computer slept)
  - a re-read is refused, or finds the cache already gone
  - Claude Code is disconnected from this app

Only what was sent "as is" to Anthropic is re-sent, with the headers it came
with. They are held in memory and never written anywhere, so nothing is kept
warm across a restart of the app.
"""

import asyncio
import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from middleware.base import Middleware, ProxyRequest, ProxyResponse

from .cache_lifetime import shorten

logger = logging.getLogger("voitta-desktop.optimizers")

PING_S = 3300           # re-read this long after the last request started
LATEST_S = 3480         # start no re-read after this: the entry must still be there when it arrives
TIMEOUT_S = 60
MAX_PINGS = 8
CHECK_S = 20
HIT = 0.9               # less than this share of the prompt read from the cache: it was gone
ANTHROPIC = "https://api.anthropic.com"
# One <pid>.json per open Claude Code window.
SESSIONS_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
# How Claude Code's request for a compaction summary begins: that conversation is over.
COMPACTING = "Your task is to create a detailed summary"
_MAX_CONVERSATIONS = 50


@dataclass
class _Idle:
    thread: str
    path: str
    headers: dict = field(repr=False)      # holds the login
    body: bytes = field(repr=False)
    # Start of the last request that used the cache, on both clocks: the wall
    # clock can be set back, and the monotonic one may stop while asleep.
    last: tuple[float, float]
    pings: int = 0

    def age(self) -> float:
        retval = max(a - b for a, b in zip(_now(), self.last))
        return retval


def _now() -> tuple[float, float]:
    retval = (time.time(), time.monotonic())
    return retval


def _started_by(pid: int, moment: float) -> bool:
    """False if the process started after ``moment``: the number was given to another one since."""
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                         env=dict(os.environ, LC_ALL="C")).stdout.strip()
    retval = bool(out) and datetime.strptime(out, "%a %b %d %H:%M:%S %Y").timestamp() <= moment + 5
    return retval


def _compacting(body: dict) -> bool:
    messages = body.get("messages") or [{}]
    content = messages[-1].get("content")
    blocks = content if isinstance(content, list) else [{"text": content}]
    retval = any(COMPACTING in str(b.get("text") or "") for b in blocks if isinstance(b, dict))
    return retval


def window_is_open(session: str) -> bool:
    """Whether a running Claude Code window has this session. False if that can't be told."""
    retval = False
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            window = json.loads(path.read_text(encoding="utf-8"))
            if window.get("sessionId") != session:
                continue
            started = window.get("startedAt")
            retval = retval or _running(int(window["pid"]), started / 1000 if started else None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            continue
    return retval


def _running(pid: int, started: float | None) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass                            # running, as another user
    except OSError:
        return False
    retval = started is None or _started_by(pid, started)
    return retval


def ping_body(body: dict) -> dict | None:
    """The request that re-reads this one's cache, or None if the API would refuse it."""
    choice = body.get("tool_choice")
    refused = (
        (body.get("thinking") or {}).get("type") == "enabled"
        or (body.get("output_config") or {}).get("format")
        or (isinstance(choice, dict) and choice.get("type") in ("any", "tool"))
        or body.get("compaction") or body.get("thread")
    )
    retval = None
    if not refused:
        retval = {k: v for k, v in body.items() if k != "stream"}
        retval["max_tokens"] = 0
    return retval


class KeepWarm(Middleware):
    """Runs last, so it holds the request as it was sent."""

    def __init__(self, tracker, enabled: bool = False):
        self.tracker = tracker
        self.enabled = enabled
        self.upstream = lambda: ANTHROPIC       # where "as is" requests go now
        self.is_as_is = lambda session: True    # the window's requests still go there with its own login
        self.on_ping = None                     # called with each re-read, for the savings figure
        self._started: dict[int, tuple[tuple[float, float], str]] = {}     # requests under way
        self._idle: dict[str, _Idle] = {}       # by session: the window's latest conversation

    async def on_request(self, request: ProxyRequest) -> ProxyRequest:
        if self.enabled:
            self._started[id(request)] = (_now(), request.headers.get("X-Claude-Code-Session-Id", ""))
        return request

    async def on_response_done(self, request: ProxyRequest, response: ProxyResponse):
        started, session = self._started.pop(id(request), (None, ""))
        if not session or request.path.split("?")[0] != "/v1/messages":
            return
        body = request.json
        agent = next((v for k, v in request.headers.items() if k.lower() == "user-agent"), "")
        if body and response.status == 200 and _compacting(body):
            self._idle.pop(session, None)       # the next message starts from the summary
            return
        # Side requests (titles) have no tools; sub-agents and API-key logins have no one-hour
        # marker; "sdk-" is claude -p and programs built on the Agent SDK.
        if (not body or not body.get("tools") or shorten(body) is body
                or not agent.startswith("claude-cli/") or "sdk-" in agent):
            return
        if response.status != 200 and request.as_is:
            return                  # refused: what an earlier request cached is still there
        self._idle.pop(session, None)
        if not request.as_is or self.upstream() != ANTHROPIC:
            return
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ("accept-encoding", "accept")}
        self._idle[session] = _Idle(self.tracker.peek_thread_id(session, body), request.path, headers,
                                    request.body, started)
        if len(self._idle) > _MAX_CONVERSATIONS:
            self._idle.pop(next(iter(self._idle)))

    async def run(self) -> None:
        """Re-read what is due, for as long as the app runs."""
        async with ClientSession(timeout=ClientTimeout(total=TIMEOUT_S)) as http:
            while True:
                await asyncio.sleep(CHECK_S)
                try:
                    await self.check(http)
                except Exception:
                    logger.exception("KeepWarm: check failed")

    async def check(self, http: ClientSession) -> None:
        if not self.enabled:
            self._idle.clear()
            return
        # Together, so that one slow answer can't make another conversation miss its hour.
        await asyncio.gather(*(self._reread(http, session, idle) for session, idle in list(self._idle.items())
                               if self._due(session, idle)))

    def forget(self) -> None:
        """Keep nothing warm that was seen so far: Claude Code was disconnected, so its windows may
        go on without us. A window that still sends requests here is picked up again."""
        self._idle.clear()

    def _due(self, session: str, idle: _Idle) -> bool:
        under_way = any(s == session for _, s in self._started.values())
        retval = self.enabled and self._idle.get(session) is idle and idle.age() >= PING_S and not under_way
        return retval

    async def _reread(self, http: ClientSession, session: str, idle: _Idle) -> None:
        try:
            why = await self._stop_reason(session, idle)
            # Asked again: things may have changed while _stop_reason looked for the window.
            if not why and self._due(session, idle):
                why = await self._ping(http, session, idle)
        except Exception as e:
            logger.exception("KeepWarm: re-reading %s failed", session[:8])
            why = f"an error ({type(e).__name__})"
        if why:
            logger.info("KeepWarm: %s no longer kept warm: %s", session[:8], why)
            if self._idle.get(session) is idle:
                self._idle.pop(session, None)

    async def _stop_reason(self, session: str, idle: _Idle) -> str:
        # The only wait comes first, so that what follows still holds when the re-read is sent.
        is_open = await asyncio.to_thread(window_is_open, session)
        retval = ""
        if idle.age() > LATEST_S:
            retval = "too late to re-read it before it expires"
        elif idle.pings >= MAX_PINGS:
            retval = f"idle through {MAX_PINGS} re-reads"
        elif self.upstream() != ANTHROPIC or not self.is_as_is(session):
            retval = "its requests now go elsewhere"
        elif not is_open:
            retval = "no open window has it"
        return retval

    async def _ping(self, http: ClientSession, session: str, idle: _Idle) -> str:
        """Re-read the conversation once. Returns why to stop, or "" to go on."""
        body = ping_body(json.loads(idle.body))
        if body is None:
            return "its requests can't be re-read"
        data = json.dumps(body, separators=(",", ":")).encode()
        # Counted before it is sent, so that no failure can send it twice.
        idle.last = _now()
        started = idle.last[0]
        idle.pings += 1
        try:
            async with http.post(ANTHROPIC + idle.path, data=data, headers=idle.headers,
                                 allow_redirects=False) as response:
                status, text = response.status, await response.text()
        except (OSError, ClientError, asyncio.TimeoutError) as e:
            return f"the re-read failed ({type(e).__name__})"
        if status != 200:
            return f"the re-read was refused ({status})"
        try:
            usage = json.loads(text)["usage"]
            read = usage.get("cache_read_input_tokens") or 0
            written = (usage.get("cache_creation_input_tokens") or 0) + (usage.get("input_tokens") or 0)
        except (ValueError, KeyError, TypeError, AttributeError):
            return "the answer to the re-read had no usage"
        logger.info("KeepWarm: %s re-read %d of %d (%d tokens read, %d not)",
                    session[:8], idle.pings, MAX_PINGS, read, written)
        if self.on_ping:
            self.on_ping(thread=idle.thread, session=session, ts=started, sent=body, response_text=text)
        retval = "" if read and read >= HIT * (read + written) else "its cache was already gone"
        return retval
