"""What a piece of a request weighs, in the units the estimator is fitted on.

Text-like content is counted in characters and images in pixels (after the
API's documented resize). Neither is a token count: the ledger converts them
with coefficients fitted per model on billed usage (savings/fit.py).

Content that can't be sized this way is counted as ``unknown``: documents,
redacted thinking, images whose size can't be read, and images for a model
whose resize rule isn't documented here. A measurement that depends on an
unknown piece is not made.

Thinking blocks count as zero here: their text isn't sent back, only a
signature, and their tokens are known from billing instead (the recorder maps
each signature to the thinking tokens of the response that produced it).
Callers that can't map a thinking block must count it as unknown themselves.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass

from middleware.models import parse_image_dimensions

# Largest image the API keeps: long edge in px, total pixels. Opus 4.7 and
# Sonnet 5 introduced 2576 px / 3.75 MP and later models kept it; earlier
# models resize to 1568 px / about 1.15 MP. A model matching neither list has
# no documented rule here, so its images are unknown.
_HIGH_RES = ("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-sonnet-5",
             "claude-haiku-5", "claude-fable-", "claude-mythos-")
_STANDARD_RES = ("claude-opus-4-", "claude-sonnet-4-", "claude-haiku-4-", "claude-3")
_CAPS = {"high": (2576, 3_750_000), "standard": (1568, 1_150_000)}

VT_TOOL_RE = re.compile(r"^mcp__[A-Za-z0-9_-]+__get_vt_object$")


@dataclass(frozen=True)
class Units:
    chars: int = 0
    pixels: int = 0
    unknown: int = 0          # pieces that could not be sized

    def __add__(self, o: "Units") -> "Units":
        return Units(self.chars + o.chars, self.pixels + o.pixels, self.unknown + o.unknown)

    def __sub__(self, o: "Units") -> "Units":
        return Units(self.chars - o.chars, self.pixels - o.pixels, self.unknown - o.unknown)

    def __bool__(self) -> bool:
        return bool(self.chars or self.pixels or self.unknown)


ZERO = Units()


def image_cap(model: str) -> tuple[int, int] | None:
    m = model or ""
    if m.startswith(_HIGH_RES):
        return _CAPS["high"]
    if m.startswith(_STANDARD_RES):
        return _CAPS["standard"]
    return None


def _dimensions(data: str, media_type: str) -> tuple[int, int]:
    # Most headers are in the first few KB; a JPEG with a large EXIF block
    # needs more, so retry with a longer prefix before giving up.
    for n in (8_192, 349_528):
        head = data[:n]
        try:
            raw = base64.b64decode(head + "=" * (-len(head) % 4))
        except ValueError:
            return 0, 0
        w, h = parse_image_dimensions(raw, media_type)
        if w > 0 and h > 0:
            return w, h
        if len(data) <= n:
            break
    return 0, 0


def image_pixels(block: dict, model: str) -> int | None:
    """Pixels the API keeps of an image block, or None if unknown."""
    cap = image_cap(model)
    src = block.get("source") or {}
    if cap is None or src.get("type") != "base64":
        return None
    w, h = _dimensions(src.get("data") or "", src.get("media_type", "image/png"))
    if w <= 0 or h <= 0:
        return None
    long_cap, px_cap = cap
    scale = min(1.0, long_cap / max(w, h), (px_cap / (w * h)) ** 0.5)
    return int(round(w * h * scale * scale))


def _json_len(value) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def block_units(block, model: str) -> Units:
    if isinstance(block, str):
        return Units(chars=len(block))
    if not isinstance(block, dict):
        return Units(unknown=1)
    t = block.get("type")
    if t == "text":
        return Units(chars=len(block.get("text") or ""))
    if t == "thinking":
        return ZERO
    if t == "redacted_thinking":
        return Units(unknown=1)
    if t == "image":
        px = image_pixels(block, model)
        return Units(pixels=px) if px is not None else Units(unknown=1)
    if t == "document":
        return Units(unknown=1)
    if t == "tool_use":
        return Units(chars=len(block.get("name") or "") + _json_len(block.get("input", {})))
    if t == "tool_result":
        content = block.get("content")
        if content is None or isinstance(content, str):
            return Units(chars=len(content or ""))
        total = ZERO
        for part in content:
            total = total + block_units(part, model)
        return total
    # Server tool blocks and anything newer: their JSON, without cache markers.
    return Units(chars=_json_len({k: v for k, v in block.items() if k != "cache_control"}))


class Sizer:
    """Sizes messages for one request, remembering each message object it has seen."""

    def __init__(self, model: str):
        self.model = model
        self._memo: dict[int, tuple[object, Units]] = {}

    def message(self, message) -> Units:
        hit = self._memo.get(id(message))
        if hit is not None and hit[0] is message:
            return hit[1]
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            u = Units(chars=len(content))
        else:
            u = ZERO
            for block in content or []:
                u = u + block_units(block, self.model)
        self._memo[id(message)] = (message, u)
        return u

    def messages(self, messages) -> Units:
        total = ZERO
        for m in messages:
            total = total + self.message(m)
        return total


def thinking_signatures(message) -> list[str]:
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b.get("signature") or "" for b in content
            if isinstance(b, dict) and b.get("type") == "thinking" and b.get("signature")]


def fetch_calls(messages) -> list[tuple[str, int]]:
    """(id, size in chars) of each get_vt_object call in these messages."""
    out = []
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and VT_TOOL_RE.match(b.get("name") or ""):
                out.append((b.get("id") or "", block_units(b, "").chars))
    return out


def fetch_results(messages, ids: set[str], model: str) -> Units:
    """Size of the tool results answering the given get_vt_object calls."""
    total = ZERO
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in ids:
                total = total + block_units(b, model)
    return total
