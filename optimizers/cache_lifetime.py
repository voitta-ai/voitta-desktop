"""Ask for the cheap cache lifetime where nobody pauses. Touches no content.

On a subscription login Claude Code marks its prompt-cache breakpoints with a
one-hour lifetime, billed at 2x the input price per token written. The default
five-minute lifetime costs 1.25x, and every read restarts it, so a run whose
requests start less than five minutes apart gets the same cache hits for less.
(With an API key Claude Code already asks for five minutes: nothing changes.)

Only headless runs (``claude -p``) are changed. An interactive window waits for
its person, and one pause of over five minutes rewrites the whole prompt, so it
keeps the client's markers. (Sub-agents need nothing: Claude Code 2.1.358 asks
for five minutes there itself.)

Only the markers in ``messages`` change. Those on the system prompt and tools
stay as sent: other sessions share that prefix, and the API wants longer
lifetimes before shorter ones. Markers are not content, so the model sees the
same prompt and no tool call or thinking block is affected.

A thread that pauses for five minutes to an hour (a long build, a slow
sub-agent, a later ``--continue``) pays for a rewrite that the one-hour cache
would have avoided, usually more than it had saved. From that request on it
keeps the client's markers. So does a conversation first seen part way through,
such as one continued after the app restarted: its pauses are unknown.
"""

import logging
import time

from middleware.base import Middleware, ProxyRequest, ProxyResponse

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
    source = block.get("source")
    if isinstance(source, dict):        # a document made of content blocks
        shortened = _shorten_block(source)
        if shortened is not source:
            retval = dict(retval, source=shortened)
    inner = block.get("content")
    if isinstance(inner, list):
        shortened = [_shorten_block(b) for b in inner]
        if any(a is not b for a, b in zip(shortened, inner)):
            retval = dict(retval, content=shortened)
    return retval


def shorten(body: dict) -> dict:
    """The body with every 1h marker in ``messages`` at 5m; the same object if there is none.

    A top-level ``cache_control`` marks the last message, so it changes with them.
    """
    messages = body.get("messages") or []
    shortened = [_shorten_block(m) for m in messages]
    changed = any(a is not b for a, b in zip(shortened, messages))
    retval = dict(body, messages=shortened) if changed else body
    top = body.get("cache_control")
    if isinstance(top, dict) and top.get("ttl") == "1h":
        retval = dict(retval, cache_control=dict(top, ttl="5m"))
    return retval


class CacheLifetime(Middleware):
    """Runs after the optimizer pipeline, so it also covers the marker the pipeline may add."""

    def __init__(self, tracker, enabled: bool = False):
        self.tracker = tracker
        self.enabled = enabled
        # thread id -> (start of its last answered request, it has paused past five minutes)
        self._threads: dict[str, tuple[float | None, bool]] = {}

    def _paused(self, thread: str, messages: list, now: float) -> bool:
        """True once the thread has let a five-minute entry lapse, or if it was already
        under way when first seen. The clock runs from the last answered request (see
        on_response_started): one that failed did not touch the cache."""
        under_way = any(isinstance(m, dict) and m.get("role") == "assistant" for m in messages)
        last, paused = self._threads.pop(thread, (None, under_way))
        retval = paused or (last is not None and now - last > SHORT_S)
        self._threads[thread] = (last, retval)
        if len(self._threads) > _MAX_THREADS:
            self._threads.pop(next(iter(self._threads)))
        return retval

    async def on_request(self, request: ProxyRequest) -> ProxyRequest:
        if not self.enabled or request.path.split("?")[0] != "/v1/messages":
            return request
        body = request.json
        if not body or not isinstance(body.get("messages"), list) or not body["messages"]:
            return request
        sid = request.headers.get("X-Claude-Code-Session-Id", "")
        thread = self.tracker.peek_thread_id(sid, body)
        if not sid or not is_headless(request.headers):
            return request
        now = time.time()       # not monotonic(): on a Mac that stands still during sleep, and the cache does not
        request.cache_use = (thread, now)
        if self._paused(thread, body["messages"], now):
            return request
        shortened = shorten(body)
        if shortened is not body:
            request.json = shortened
            logger.info("CacheLifetime: 5-minute cache writes for %s", thread[:8])
        return request

    async def on_response_started(self, request: ProxyRequest, response: ProxyResponse) -> ProxyResponse:
        if request.cache_use and response.status == 200:
            thread, started = request.cache_use
            if thread in self._threads:
                last, paused = self._threads[thread]
                self._threads[thread] = (max(last or started, started), paused)
        return response
