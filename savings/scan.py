"""Reads what the ledger needs from a /v1/messages response, as it streams by.

Keeps only small facts — usage, whether the stream finished, the names of the
tools the model called, and the signatures of its thinking blocks — so the
response text itself is never held. A compressed or non-streaming response is
buffered and read at the end.
"""

from __future__ import annotations

import codecs
import json

from middleware.base import decompress


class ResponseScanner:
    def __init__(self, content_type: str = "", encoding: str = ""):
        self.sse = "text/event-stream" in (content_type or "")
        self.encoding = (encoding or "").strip().lower()
        self._buffer: list[bytes] | None = [] if (self.encoding or not self.sse) else None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._line = ""
        self.usage: dict = {}
        self.model = ""
        self.complete = False
        self.tool_names: list[str] = []
        self._signatures: dict[int, str] = {}

    @property
    def signatures(self) -> list[str]:
        return [s for _, s in sorted(self._signatures.items()) if s]

    def feed(self, chunk: bytes) -> None:
        if self._buffer is not None:
            self._buffer.append(chunk)
            return
        text = self._line + self._decoder.decode(chunk)
        lines = text.split("\n")
        self._line = lines.pop()
        for line in lines:
            self._event_line(line)

    def finish(self) -> None:
        if self._buffer is not None:
            text = decompress(b"".join(self._buffer), self.encoding)
            self._buffer = None
            if self.sse:
                for line in text.split("\n"):
                    self._event_line(line)
            else:
                self._json_body(text)
            return
        tail = self._line + self._decoder.decode(b"", final=True)
        self._line = ""
        if tail:
            self._event_line(tail)

    def _event_line(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("data:"):
            return
        try:
            data = json.loads(line[5:].strip())
        except (json.JSONDecodeError, ValueError):
            return
        t = data.get("type")
        if t == "message_start":
            message = data.get("message") or {}
            self.model = message.get("model") or self.model
            self.usage.update(message.get("usage") or {})
        elif t == "message_delta":
            self.usage.update(data.get("usage") or {})
        elif t == "message_stop":
            self.complete = True
        elif t == "content_block_start":
            block = data.get("content_block") or {}
            if block.get("type") == "tool_use":
                self.tool_names.append(block.get("name") or "")
            elif block.get("type") == "thinking":
                self._signatures[data.get("index", 0)] = block.get("signature") or ""
        elif t == "content_block_delta":
            delta = data.get("delta") or {}
            if delta.get("type") == "signature_delta":
                i = data.get("index", 0)
                self._signatures[i] = self._signatures.get(i, "") + (delta.get("signature") or "")

    def _json_body(self, text: str) -> None:
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return
        if data.get("type") != "message":
            return
        self.model = data.get("model") or self.model
        self.usage.update(data.get("usage") or {})
        self.complete = data.get("stop_reason") is not None
        for i, block in enumerate(data.get("content") or []):
            if block.get("type") == "tool_use":
                self.tool_names.append(block.get("name") or "")
            elif block.get("type") == "thinking":
                self._signatures[i] = block.get("signature") or ""
