"""Write path: turn one finished request into a row of raw facts.

The recorder keeps, per API thread, a small state from the previous request.
Each new request is classified:

  start       first request of a thread, or of a segment after a compaction
  cold        the cache would have been cold with the optimizer off too: the
              gap was longer than the cache lifetime, or the system prompt,
              tools, model or speed changed
  warm        the cache hit: read >= previous read + previous writes
  lapse       the cache missed after a pause longer than the lifetime the
              optimizer asked for, but not longer than the client's: with the
              optimizer off it would have hit
  bridged     with the optimizer off the cache would have expired since the
              previous request, but keep-warm re-reads kept it alive
  rewrite     the cache missed and the optimizer had changed a message the
              previous request also had: the miss is the optimizer's doing
  miss        the cache missed and the optimizer had changed nothing earlier:
              the cause is unknown, so this request is not compared
  unmeasured  this request can't be paired with the previous one (the client
              rewrote earlier messages, a request was not recorded, or the
              optimizer changed the number of messages); the segment is not
              compared until the next compaction

Keep-warm re-reads (optimizers/keep_warm.py) are stored apart from the rows.
They only tell the next request how long its cache entry had been idle.

What the optimizer removed is sized on every request as the original body
minus the sent body, never accumulated, so sizing errors can't add up over a
session. Text is sized in characters, images in pixels, thinking in the
tokens billed for it when the model wrote it. Converting characters and
pixels to tokens and pricing are done when a report is built
(savings/report.py), so the rows never change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field

from .sizes import ZERO, Units, VT_TOOL_RE, _json_len, block_units, thinking_signatures
from .store import Store

logger = logging.getLogger("voitta-desktop.savings")

COMPACT_PREFIX = "This session is being continued from a previous conversation"
_MAX_THINKING = 4000        # thinking blocks remembered per thread

# Cache markers move between requests without changing content; hashes ignore them.
_MARKER_AFTER = re.compile(r',"cache_control":\{[^{}]*\}')
_MARKER_FIRST = re.compile(r'"cache_control":\{[^{}]*\},')


@dataclass
class RequestFacts:
    thread: str
    session: str
    ts: float                          # when the request arrived
    original: dict                     # the body the client sent
    sent: dict                         # the body forwarded upstream
    usage: dict
    model: str                         # the model that answered
    complete: bool                     # the response finished
    tool_names: list[str]              # tools the response called
    signatures: list[str]              # signatures of the response's thinking blocks
    priced: bool                       # answered by api.anthropic.com
    mismatch: str = ""                 # anthropic-thinking-prefix-mismatch header, if any
    changes: dict[str, list] = field(default_factory=dict)   # optimizer -> [(index, before, after)]


# ── Hashing ────────────────────────────────────────────────────────────────

def _digest(obj) -> bytes:
    s = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    if '"cache_control"' in s:
        s = _MARKER_FIRST.sub("", _MARKER_AFTER.sub("", s))
    return hashlib.sha1(s.encode()).digest()


def _as_blocks(content):
    """String content as the one text block the API reads it as.

    Claude Code sends the same message both ways: as a block list while it
    carries a cache marker, as a plain string once it doesn't (seen on its
    mid-conversation system messages). The API and its cache treat the two
    as identical, so hashes must too.
    """
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _message_digest(m) -> bytes:
    if isinstance(m, dict) and isinstance(m.get("content"), str):
        m = dict(m, content=_as_blocks(m["content"]))
    return _digest(m)


class _Digests:
    """Digest per message object, for one request."""

    def __init__(self):
        self._d: dict[int, tuple[object, bytes]] = {}

    def __call__(self, m) -> bytes:
        hit = self._d.get(id(m))
        if hit is not None and hit[0] is m:
            return hit[1]
        d = _message_digest(m)
        self._d[id(m)] = (m, d)
        return d

    def chain(self, messages: list) -> list[str]:
        """chain[k]: hash of messages[:k]."""
        out = [""]
        h = hashlib.sha1()
        for m in messages:
            h.update(self(m))
            out.append(h.hexdigest())
        return out


def _context_hash(body: dict) -> str:
    return _digest([_as_blocks(body.get("system")), body.get("tools")]).hex()


def _cache_ttl(body: dict) -> int:
    """Lifetime in seconds of the cache entries for the request's messages.

    From the markers in ``messages`` and the top-level one, which marks the last
    message; from those on the system prompt and tools if there are none. 1h if
    any of them asks for it. Finds the markers that optimizers/cache_lifetime.py
    changes.
    """
    def markers(items):
        for i in items if isinstance(items, list) else []:
            if isinstance(i, dict):
                cc = i.get("cache_control")
                if isinstance(cc, dict):
                    yield cc.get("ttl", "5m")
                yield from markers(i.get("content"))
                yield from markers([i.get("source")])       # a document made of content blocks
    found = set(markers([{"cache_control": body.get("cache_control")}]))
    for m in body.get("messages") or []:
        if isinstance(m, dict):
            found |= set(markers(m.get("content")))
    if not found:
        found = set(markers(body.get("tools"))) | set(markers(body.get("system")))
    retval = 3600 if "1h" in found else 300
    return retval


def _written(usage: dict, ttl: int) -> tuple[int, int]:
    """Tokens written to the cache with a 1h and a 5m lifetime."""
    split = usage.get("cache_creation")
    if isinstance(split, dict):
        retval = (int(split.get("ephemeral_1h_input_tokens") or 0), int(split.get("ephemeral_5m_input_tokens") or 0))
    else:
        cc = int(usage.get("cache_creation_input_tokens") or 0)
        retval = (cc, 0) if ttl == 3600 else (0, cc)
    return retval


def _first_user_text(body: dict) -> str:
    for m in body.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        for b in c or []:
            if isinstance(b, dict) and b.get("type") == "text":
                return b.get("text") or ""
        return ""
    return ""


def _shape(m) -> tuple[str, str]:
    """(digest, role and block types with text lengths) of a message, for diagnosing rewrites."""
    if not isinstance(m, dict):
        return "", repr(type(m))
    c = m.get("content")
    if isinstance(c, str):
        desc = f"{m.get('role')}:str({len(c)})"
    else:
        parts = []
        for b in c or []:
            if not isinstance(b, dict):
                parts.append("?")
                continue
            t = b.get("type", "?")
            n = len(b.get("text") or b.get("thinking") or "") if t in ("text", "thinking") else ""
            parts.append(f"{t}{'(' + str(n) + ')' if n != '' else ''}")
        desc = f"{m.get('role')}:[{','.join(parts)}]"
    return _message_digest(m).hex()[:12], desc


def _sig(signature: str) -> str:
    return hashlib.sha1(signature.encode()).hexdigest()[:16]


def _blocks(m) -> list:
    c = m.get("content") if isinstance(m, dict) else None
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


# ── Sizing ─────────────────────────────────────────────────────────────────

class _UnitsCache:
    """Units per message digest, kept across requests (old messages repeat every request)."""

    def __init__(self, size: int = 50_000):
        self._d: OrderedDict[bytes, Units] = OrderedDict()
        self._size = size

    def get(self, digest: bytes, message, model: str) -> Units:
        key = digest + model.encode()
        u = self._d.get(key)
        if u is None:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                u = Units(chars=len(content))
            else:
                u = ZERO
                for b in content or []:
                    u = u + block_units(b, model)
            self._d[key] = u
            if len(self._d) > self._size:
                self._d.popitem(last=False)
        else:
            self._d.move_to_end(key)
        return u


@dataclass
class Removed:
    units: Units = ZERO
    think: float = 0.0            # thinking tokens, from billing
    think_unknown: int = 0        # removed thinking of unknown size (count of responses)

    def as_list(self) -> list:
        return [self.units.chars, self.units.pixels, self.units.unknown, round(self.think), self.think_unknown]


def _zero_fetch() -> dict:
    return {"chars": 0, "pixels": 0, "unknown": 0, "out": 0, "think": 0, "rounds": 0}


# ── Recorder ───────────────────────────────────────────────────────────────

class Recorder:
    def _log_rewrite(self, thread: str, S: dict, orig: list, chain_o: list) -> None:
        """Say which earlier message changed, and how (no content), so the cause can be found."""
        prev = S.get("shapes")
        if not prev:
            logger.warning("savings: %s: earlier messages changed (had %d, now %d); no shapes kept (restart)",
                           thread, S["n"], len(orig))
            return
        k = next((i for i in range(min(len(prev), len(orig))) if prev[i][0] != _shape(orig[i])[0]),
                 min(len(prev), len(orig)))
        logger.warning("savings: %s: earlier messages changed (had %d, now %d; first difference at %d): was %s, now %s",
                       thread, S["n"], len(orig), k, prev[k][1] if k < len(prev) else None,
                       _shape(orig[k])[1] if k < len(orig) else None)

    def __init__(self, store: Store):
        self.store = store
        self._states: dict[str, dict] = {}
        self._units = _UnitsCache()

    def _state(self, thread: str) -> dict | None:
        if thread not in self._states:
            s = self.store.thread_state(thread)
            if s is None:
                return None
            self._states[thread] = s
        return self._states[thread]

    def gap(self, thread: str) -> None:
        """A request of this thread was not recorded: stop comparing until its next compaction."""
        S = self._state(thread)
        if S is not None and not S.get("unmeasured"):
            S["unmeasured"] = "a request was not recorded"
            S["gap"] = True

    def reread(self, *, thread: str, session: str, ts: float, sent: dict, usage: dict, model: str) -> None:
        """A keep-warm re-read of this thread's last request."""
        w1h, w5m = _written(usage, _cache_ttl(sent))
        row = dict(ts=ts, thread=thread, session=session, model=model, speed=usage.get("speed") or "standard",
                   geo=usage.get("inference_geo") or "", input=int(usage.get("input_tokens") or 0),
                   read=int(usage.get("cache_read_input_tokens") or 0), w1h=w1h, w5m=w5m,
                   output=int(usage.get("output_tokens") or 0))
        S = self._state(thread)
        state = None
        if S is not None:
            S["reread_ts"] = max(ts, S.get("reread_ts", 0))
            state = {k: v for k, v in S.items() if k != "shapes"}
        self.store.commit_reread(row, thread, state)

    def _context_tokens(self, sent: dict, dg: _Digests, model: str, prompt: int) -> int:
        """Tokens of the system prompt and tools, by their share of the body's characters.

        Images and thinking in the messages are left out, so this errs high.
        """
        context = _json_len([sent.get("system"), sent.get("tools")])
        total = context + sum(self._size(m, dg, model).chars for m in sent.get("messages") or [])
        retval = round(prompt * context / total)
        return retval

    def _size(self, m, dg: _Digests, model: str) -> Units:
        return self._units.get(dg(m), m, model)

    def removed(self, pairs, dg: _Digests, model: str, thinking: dict) -> Removed:
        """What turning each ``before`` into ``after`` removed."""
        r = Removed()
        gone: set[str] = set()
        for before, after in pairs:
            r.units = r.units + (self._size(before, dg, model) - self._size(after, dg, model))
            gone |= {_sig(s) for s in thinking_signatures(before)} - {_sig(s) for s in thinking_signatures(after)}
        groups: dict[str, list[str]] = {}
        for h in gone:
            t = thinking.get(h)
            if t is None:
                r.think_unknown += 1
            else:
                groups.setdefault(t[0], []).append(h)
        for gid, hs in groups.items():
            members = sum(1 for t in thinking.values() if t[0] == gid)
            if len(hs) == members:
                r.think += thinking[hs[0]][1]       # the whole response's thinking tokens
            else:
                r.think_unknown += 1                 # part of one response's thinking: size unknown
        return r

    def record(self, f: RequestFacts) -> dict | None:
        u = f.usage or {}
        if "input_tokens" not in u:
            return None
        orig = f.original.get("messages") or []
        sent = f.sent.get("messages") or []
        model = f.model or f.original.get("model") or ""
        speed = u.get("speed") or "standard"
        ttl = _cache_ttl(f.sent)
        ttl_off = max(ttl, _cache_ttl(f.original))      # with the client's own markers

        inp = int(u.get("input_tokens") or 0)
        read = int(u.get("cache_read_input_tokens") or 0)
        w1h, w5m = _written(u, ttl)
        P = inp + read + w1h + w5m
        C = read + w1h + w5m

        dg = _Digests()
        chain_o = dg.chain(orig)
        chain_s = dg.chain(sent)
        h_ctx = _context_hash(f.original)
        S = self._state(f.thread)
        thinking = {k: tuple(v) for k, v in S["thinking"].items()} if S else {}

        row = dict.fromkeys(("moved", "p_prev", "c_prev", "g_out", "g_think", "g_chars", "g_pixels", "g_unknown",
                             "calib", "do_chars", "do_pixels", "do_unknown", "do_think", "do_think_unknown",
                             "dn_chars", "dn_pixels", "dn_unknown", "f_chars", "f_pixels", "f_unknown", "f_out",
                             "f_think", "f_rounds", "fn_chars", "fn_pixels", "fn_unknown", "fn_out", "fn_think",
                             "fn_rounds", "fn_calls", "fetch_only", "fetch_out",
                             "ctx_tokens"), 0)
        row.update(ts=f.ts, thread=f.thread, session=f.session, model=model, speed=speed,
                   geo=u.get("inference_geo") or "", priced=int(f.priced), ttl=ttl, ttl_off=ttl_off,
                   input=inp, read=read, w1h=w1h, w5m=w5m, output=int(u.get("output_tokens") or 0),
                   mismatch=f.mismatch or "", attrib={}, fetch_model="", fetch_speed="")
        closed = None
        seg_no = S["seg_no"] if S else 0
        unmeasured = S.get("unmeasured") if S else None
        n = S["n"] if S else 0
        extends = S is not None and len(orig) >= n and chain_o[n] == S["h_orig"]
        compaction = _first_user_text(f.original).lstrip().startswith(COMPACT_PREFIX)
        fetch = _zero_fetch()
        fetch_ids: list[str] = []
        measured = False

        if S is None or (not extends and compaction):
            kind = "start"
            closed = (S["segment"], "compaction") if S else None
            seg_no += 1
            unmeasured = None
            thinking = {}
            n = 0
            measured = True
        elif not extends:
            kind = "unmeasured"
            closed = (S["segment"], "rewrite")
            seg_no += 1
            unmeasured = "the client rewrote earlier messages"
            self._log_rewrite(f.thread, S, orig, chain_o)
        elif unmeasured:
            kind = "unmeasured"
            if S.pop("gap", False):
                closed = (S["segment"], "gap")
                seg_no += 1
        else:
            measured = True
            fetch = dict(S["fetch"])
            fetch_ids = list(S["fetch_ids"])
            moved = chain_s[n] != S["h_sent"]
            ttl_prev = S.get("ttl_off", S["ttl"])
            pause_off = f.ts - S["ts"]                                      # since the previous request
            pause = min(pause_off, f.ts - S.get("reread_ts", S["ts"]))      # since the entry was last used
            cold = (pause > ttl_prev or h_ctx != S["h_ctx"] or model != S["model"]
                    or speed != S["speed"])
            hit = read >= S["C"]
            if cold:
                kind = "cold"
            elif pause_off > ttl_prev:
                kind = "bridged" if hit or moved else "miss"
                row["ctx_tokens"] = self._context_tokens(f.sent, dg, model, P)
            else:
                kind = "warm" if hit else "lapse" if pause > S["ttl"] else "rewrite" if moved else "miss"
            row.update(moved=int(moved), p_prev=S["P"], c_prev=S["C"])

            # Growth: the messages appended since the previous request, as the client sent them.
            new = orig[n:]
            assistants = [m for m in new if isinstance(m, dict) and m.get("role") == "assistant"]
            billed_reply = len(assistants) == 1 and S["out"] is not None
            if billed_reply:
                row.update(g_out=S["out"] - S["out_think"], g_think=S["out_think"])
            g = ZERO
            g_unknown_thinking = 0
            for m in new:
                if billed_reply and m is assistants[0]:
                    continue
                g = g + self._size(m, dg, model)
                if any(m is x for x in assistants):
                    g_unknown_thinking += sum(1 for b in _blocks(m) if b.get("type") == "thinking")
            row.update(g_chars=g.chars, g_pixels=g.pixels, g_unknown=g.unknown + g_unknown_thinking)
            new_untouched = all(dg(o) == dg(s) for o, s in zip(orig[n:], sent[n:]))
            row["calib"] = int(kind == "warm" and not moved and new_untouched and row["g_unknown"] == 0
                               and billed_reply and P >= S["P"] and len(sent) == len(orig))

            # Fetched-back content, which would not exist with the optimizer off.
            before = dict(fetch)
            if S["fetch_only"] and billed_reply:
                # The previous response only fetched: its whole reply, and this request, exist because of it.
                row.update(fetch_only=1, fetch_out=S["out"], fetch_model=S["model"], fetch_speed=S["speed"])
                fetch["out"] += S["out"] - S["out_think"]
                fetch["think"] += S["out_think"]
                fetch["rounds"] += 1
            for m in new:
                for b in _blocks(m):
                    if b.get("type") == "tool_use" and VT_TOOL_RE.match(b.get("name") or ""):
                        fetch_ids.append(b.get("id") or "")
                        row["fn_calls"] += 1
                        if not row["fetch_only"]:       # else counted whole, in the billed reply
                            fetch["chars"] += block_units(b, model).chars
                    elif b.get("type") == "tool_result" and b.get("tool_use_id") in fetch_ids:
                        bu = block_units(b, model)
                        fetch["chars"] += bu.chars
                        fetch["pixels"] += bu.pixels
                        fetch["unknown"] += bu.unknown
            for k in ("chars", "pixels", "unknown", "out", "think", "rounds"):
                row["fn_" + k] = fetch[k] - before[k]

        if measured:
            if len(sent) != len(orig):
                # The optimizers replace content, never whole messages; if one ever
                # does, removals can't be paired message by message.
                kind = "unmeasured"
                if S and not closed:
                    closed = (S["segment"], "rewrite")
                    seg_no += 1
                unmeasured = "the optimizer changed the number of messages"
            else:
                old = [(o, s) for o, s in zip(orig[:n], sent[:n]) if dg(o) != dg(s)]
                new_pairs = [(o, s) for o, s in zip(orig[n:], sent[n:]) if dg(o) != dg(s)]
                ro = self.removed(old, dg, model, thinking)
                rn = self.removed(new_pairs, dg, model, thinking)
                row.update(do_chars=ro.units.chars, do_pixels=ro.units.pixels, do_unknown=ro.units.unknown,
                           do_think=round(ro.think), do_think_unknown=ro.think_unknown,
                           dn_chars=rn.units.chars, dn_pixels=rn.units.pixels,
                           # thinking is never new: a reply's thinking first appears in the next request
                           dn_unknown=rn.units.unknown + rn.think_unknown + (1 if rn.think else 0))
                row["attrib"] = {name: self.removed([(b, a) for _, b, a in ch], dg, model, thinking).as_list()
                                 for name, ch in f.changes.items() if ch}
                row.update(f_chars=fetch["chars"], f_pixels=fetch["pixels"], f_unknown=fetch["unknown"],
                           f_out=fetch["out"], f_think=fetch["think"], f_rounds=fetch["rounds"])
        row["kind"] = kind
        segment_id = f"{f.thread}:{seg_no}"
        row["segment"] = segment_id

        # Remember this response's thinking, by signature: the tokens billed for it, as one group.
        out_think = int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
        if f.signatures and f.complete:
            gid = _sig(f.signatures[0])
            for s in f.signatures:
                thinking[_sig(s)] = (gid, out_think)
            while len(thinking) > _MAX_THINKING:
                thinking.pop(next(iter(thinking)))

        state = {
            "segment": segment_id, "seg_no": seg_no, "unmeasured": unmeasured,
            "n": len(orig), "h_orig": chain_o[-1], "h_sent": chain_s[-1], "h_ctx": h_ctx,
            "ts": f.ts, "P": P, "C": C, "ttl": ttl, "ttl_off": ttl_off, "model": model, "speed": speed,
            "out": int(u.get("output_tokens") or 0) if f.complete else None, "out_think": out_think,
            "fetch_only": bool(f.tool_names) and all(VT_TOOL_RE.match(t or "") for t in f.tool_names),
            "fetch": fetch, "fetch_ids": fetch_ids[-500:], "thinking": thinking,
        }
        segment = {"id": segment_id, "thread": f.thread, "session": f.session, "model": model,
                   "started": f.ts, "max_p": P, "unmeasured": unmeasured}
        self.store.commit_request(row, f.thread, state, segment, closed)
        # Per-message digest and shape, kept in memory only (not in savings.db), to
        # say which message changed if the next request rewrites an earlier one.
        state["shapes"] = [_shape(m) for m in orig]
        self._states[f.thread] = state
        return row
