"""Ask for the cheap cache lifetime where nobody pauses. Touches no content.

On a subscription login Claude Code marks its prompt-cache breakpoints with a
one-hour lifetime, billed at 2x the input price per token written. The default
five-minute lifetime costs 1.25x, and every read restarts it, so a run whose
requests start less than five minutes apart gets the same cache hits for less.
(With an API key Claude Code already asks for five minutes: nothing changes.)

Only threads that no person paces are changed: headless runs (``claude -p``)
and sub-agents. (Claude Code 2.1.358 already asks for five minutes in
sub-agents, so there it changes nothing.) An interactive window waits for its
person, and one pause of over five minutes rewrites the whole prompt, so it
keeps the client's markers.

Only the markers in ``messages`` change. Those on the system prompt and tools
stay as sent: other sessions share that prefix, and the API wants longer
lifetimes before shorter ones. Markers are not content, so the model sees the
same prompt and no tool call or thinking block is affected.

A thread that does pause past five minutes (a long build, say) pays one
rewrite; from that request on it keeps the client's one-hour markers.
"""

import logging
import time

from middleware.base import Middleware, ProxyRequest

logger = logging.getLogger("voitta-desktop.optimizers")

SHORT_S = 300
_HEADLESS = "sdk-cli"       # in the User-Agent: "claude-cli/2.1.358 (external, sdk-cli)"
_MAX_THREADS = 2000


def is_headless(headers: dict) -> bool:
    agent = next((v for k, v in headers.items() if k.lower() == "user-agent"), "")
    retval = agent.startswith("claude-cli/") and _HEADLESS in agent
    return retval


def _shorten_block(block):
    """The block with a 1h marker turned into a 5m one; the same object if it has none."""
    if not isinstance(block, dict):
        return block
    retval = block
    marker = block.get("cache_control")
    if isinstance(marker, dict) and marker.get("ttl") == "1h":
        retval = dict(block, cache_control=dict(marker, ttl="5m"))
    inner = block.get("content")
    if isinstance(inner, list):
        shortened = [_shorten_block(b) for b in inner]
        if any(a is not b for a, b in zip(shortened, inner)):
            retval = dict(retval, content=shortened)
    return retval


def shorten(body: dict) -> dict:
    """The body with every 1h marker in ``messages`` at 5m; the same object if there is none."""
    messages = body.get("messages") or []
    shortened = [_shorten_block(m) for m in messages]
    changed = any(a is not b for a, b in zip(shortened, messages))
    retval = dict(body, messages=shortened) if changed else body
    return retval


class CacheLifetime(Middleware):
    """Runs after the optimizer pipeline, so it also covers the marker the pipeline may add."""

    def __init__(self, tracker, enabled: bool = False):
        self.tracker = tracker
        self.enabled = enabled
        # thread id -> (start of its last request, it has paused past five minutes)
        self._threads: dict[str, tuple[float, bool]] = {}

    def _applies(self, request: ProxyRequest, thread: str) -> bool:
        conv = self.tracker.conversations.get(thread)
        is_subagent = bool(conv and conv.agent_id)
        retval = is_subagent or is_headless(request.headers)
        return retval

    def _paused(self, thread: str, now: float) -> bool:
        """Record this request; True once the thread has let a five-minute entry lapse."""
        last, paused = self._threads.pop(thread, (now, False))
        retval = paused or now - last > SHORT_S
        self._threads[thread] = (now, retval)
        if len(self._threads) > _MAX_THREADS:
            self._threads.pop(next(iter(self._threads)))
        return retval

    async def on_request(self, request: ProxyRequest) -> ProxyRequest:
        if not self.enabled or request.path.split("?")[0] != "/v1/messages":
            return request
        body = request.json
        if not body or not body.get("messages"):
            return request
        sid = request.headers.get("X-Claude-Code-Session-Id", "")
        thread = self.tracker.peek_thread_id(sid, body)
        if not sid or not self._applies(request, thread) or self._paused(thread, time.time()):
            return request
        shortened = shorten(body)
        if shortened is not body:
            request.json = shortened
            logger.info("CacheLifetime: 5-minute cache writes for %s", thread[:8])
        return request
