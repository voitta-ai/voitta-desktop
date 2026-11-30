"""Everything Voitta Desktop sends to an MCP client can be encoded.

A backend can return text holding half a character: a lone surrogate, such as half of an emoji's UTF-16 pair that a
JavaScript cut split. Python keeps it in a str, but it cannot be encoded as UTF-8, and the MCP library's streaming
writer then fails while sending, logs "Error in SSE writer" and closes the stream without sending the client anything
(mcp 1.26, streamable_http._run_sse_writer). On 2026-11-30 that made a browser_read answer vanish: Claude Code moved
the call to the background after 120 s and the agent waited for it indefinitely.

EncodableOutput is a FastMCP middleware on this proxy's server: every tool, resource and prompt result, from any
backend, passes through it on its way out, and any lone surrogate in it becomes U+FFFD (�). The backend that sent it
is logged, so the bug is visible where it was made. A result with nothing to replace is returned as it came.
"""

from __future__ import annotations

import logging
import re

from fastmcp.server.middleware import Middleware
from pydantic import BaseModel

logger = logging.getLogger("voitta-desktop.mcp")

_LONE = re.compile("[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]")


def encodable(value):
    """``value`` with every lone surrogate in its strings replaced by U+FFFD, and how many were replaced.

    Walks strings, dicts, lists, tuples and pydantic models (MCP results and their content blocks are models); a
    model is rebuilt only when something in it changed. Returns the same object when nothing needed replacing.
    """
    count = 0

    def fix(v):
        nonlocal count
        if isinstance(v, str):
            fixed, n = _LONE.subn("�", v)
            count += n
            return fixed
        if isinstance(v, BaseModel):
            changed = {}
            for name in type(v).model_fields:
                old = getattr(v, name)
                new = fix(old)
                if new is not old:
                    changed[name] = new
            return v.model_copy(update=changed) if changed else v
        if isinstance(v, dict):
            items = {fix(k): fix(x) for k, x in v.items()}
            return items if any(a is not b or k is not j for (k, a), (j, b) in zip(v.items(), items.items())) else v
        if isinstance(v, (list, tuple)):
            items = [fix(x) for x in v]
            return type(v)(items) if any(a is not b for a, b in zip(v, items)) else v
        return v

    out = fix(value)
    return out, count


class EncodableOutput(Middleware):
    """Replaces half characters in every tool, resource and prompt result before it is sent (module doc)."""

    def _clean(self, kind: str, name: str, result):
        out, count = encodable(result)
        if count:
            logger.warning("%s %s returned %d half character(s) (lone surrogates); replaced with U+FFFD so the "
                           "answer can be sent", kind, name, count)
        return out

    async def on_call_tool(self, context, call_next):
        return self._clean("tool", getattr(context.message, "name", "?"), await call_next(context))

    async def on_read_resource(self, context, call_next):
        return self._clean("resource", str(getattr(context.message, "uri", "?")), await call_next(context))

    async def on_get_prompt(self, context, call_next):
        return self._clean("prompt", getattr(context.message, "name", "?"), await call_next(context))
