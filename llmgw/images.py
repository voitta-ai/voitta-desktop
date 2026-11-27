"""Image limits for routed accounts: keep the newest N images, send the rest by reference.

Some providers refuse a request that holds more images than a model takes
(Venice: "This request has more images than the limit of 4"). Claude Code
resends the whole history every turn, so once a window holds too many images
every later request fails the same way. Before a routed request goes out, all
but the newest N images are swapped for the image optimizer's placeholder and
kept in its store, where ``get_vt_object`` fetches them back on demand.

N per (account, model), lowest wins:
  - a limit learned from the provider's own refusal (kept on the account)
  - the account's Images setting; on "Auto", the provider's model list
A refusal that names a limit is learned, the request trimmed to it and sent
again once, so Claude Code never sees the error.
"""

import re

from optimizers import can_resolve_refs
from optimizers.image import _image_placeholder, _store_image

from . import models

AUTO = "auto"
CHOICES = (1, 2, 3, 4, 5, 8, 10, 20)  # what the page offers besides Auto and None (0)

_IMAGE_RE = re.compile(rb'"type"\s*:\s*"image"')
# Provider wordings that name the per-request image limit.
_REFUSAL_RES = (
    re.compile(r"more images than the limit of (\d+)", re.I),
    re.compile(r"(?:at most|maximum of|up to|limit of|no more than) (\d+) images?\b", re.I),
    re.compile(r"too many images[^0-9]{0,40}(?:max(?:imum)?|limit)\D{0,10}(\d+)", re.I),
)


def setting(account: dict):
    """The account's Images choice: "auto", or a number (0 = text only)."""
    v = (account.get("options") or {}).get("max_images", AUTO)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else AUTO


def limit_for(account: dict, model: str) -> tuple[int | None, str]:
    """``(limit, source)`` for one upstream model; limit None means none known.

    source: "learned" (the provider refused more), "set" (the account's
    Images setting), "listed" (the provider's model list), or "none".
    """
    chosen = setting(account)
    if chosen != AUTO:
        found = [(chosen, "set")]
    else:
        listed = (models.catalog_entry(account, model) or {}).get("max_images")
        found = [(listed, "listed")] if isinstance(listed, int) else []
    learned = ((account.get("image_limits") or {}).get(model) or {}).get("limit")
    if isinstance(learned, int):
        found.append((learned, "learned"))
    if not found:
        return None, "none"
    return min(found, key=lambda f: f[0])


def might_exceed(raw: bytes, limit: int) -> bool:
    """Cheap check on the raw body: can it hold more than ``limit`` images?
    Only then is the body parsed. Over-counts, never under-counts."""
    return len(_IMAGE_RE.findall(raw)) > limit


def refused_limit(text: str) -> int | None:
    """The image limit a provider's error message names, if it names one."""
    for r in _REFUSAL_RES:
        if m := r.search(text or ""):
            return int(m.group(1))
    return None


def _spots(body: dict) -> list[tuple[list, int]]:
    """Every image block, oldest first: in user content and in tool results."""
    out = []
    for msg in body.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for i, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image":
                out.append((content, i))
            elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                inner = block["content"]
                out.extend((inner, j) for j, b in enumerate(inner)
                           if isinstance(b, dict) and b.get("type") == "image")
    return out


def _placeholder(image: dict, limit: int, can_fetch: bool) -> dict:
    if limit > 0 and can_fetch:
        block = _image_placeholder(image, _store_image(image))
        block["text"] = block["text"][:-1] + f"; this model takes {limit} images at a time]"
        return block
    src = image.get("source") or {}
    kb = (len(src.get("data", "")) * 3 // 4) / 1024
    why = "this model cannot see images" if limit == 0 else f"over this model's limit of {limit} images"
    return {"type": "text", "text": f"[image removed — {src.get('media_type', 'image')}, ~{kb:.0f} KB: {why}]"}


def trim(body: dict, limit: int) -> int:
    """Keep the newest ``limit`` images in ``body`` (in place); return how many
    were moved out. Moved images go to the get_vt_object store when the
    window can call it; a model that takes none gets no fetch hint, since a
    fetched image would only be moved out again."""
    spots = _spots(body)
    excess = len(spots) - limit
    if excess <= 0:
        return 0
    can_fetch = can_resolve_refs(body)
    for container, i in spots[:excess]:
        container[i] = _placeholder(container[i], limit, can_fetch)
    return excess


def note(moved: int, limit: int, source: str) -> str:
    where = "sent by reference" if limit > 0 else "left out"
    return f"{moved} older image{'s' if moved != 1 else ''} {where} (limit {limit}, {source})"
