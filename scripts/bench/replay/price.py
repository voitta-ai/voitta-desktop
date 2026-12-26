"""Price a cache setting on recorded Claude Code sessions, from what was billed.

    python price.py off,short,short+warm8 TRANSCRIPT.jsonl [...]
    python price.py --json off,short TRANSCRIPT.jsonl [...]

Reads only the billed usage, model and time of each request in a transcript,
and the length of the first prompt, so it works on any Claude Code version and
makes no API calls. (sim.py replays content through the optimizers and needs the
api-request records of older clients.)

MODES
  off      the client's own markers
  short    what optimizers/cache_lifetime.py does: 5-minute writes for
           headless runs, one-hour again after a pause
  short!   the same in every thread, interactive ones included
  warmN    one-hour writes, and the proxy re-reads an idle interactive
           conversation every 55 minutes, at most N times. warm8 is what
           optimizers/keep_warm.py does. Every conversation is charged its
           N re-reads after its last request too, as if its window stayed
           open; the app stops when the window closes.
  keepN    5-minute writes in interactive threads, and the proxy re-reads an
           idle conversation every 4.5 minutes, at most N times (not built).
           Charged the same way.
  Join with +, e.g. short+warm8.

TWO NUMBERS
  model error  "off" priced blind, from prompt sizes and times alone, against
               the bill. This is the check on the cache model.
  a mode       the bill with only the requests the mode affects repriced, so
               "off" is the bill itself. A cache miss the model cannot explain
               stays as billed in every mode.

WHAT IT CANNOT SEE
  Requests that a transcript does not record (compaction is one), cache entries
  shared between runs, and proxy restarts. After a pause of over an hour "model
  error" assumes the system prompt was still cached, which holds only if
  another session used it meanwhile.

Costs are totals (input, cache, output) at list prices from pricing/prices.py.
"""
import json
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
from pricing.prices import PRICES  # noqa: E402

SHORT_S, LONG_S, PING_S, KEEP_S = 300, 3600, 3300, 270
CHARS_PER_TOKEN = 3.5
HIT = 0.97      # a read of at least this share of the previous prompt is a full hit


def _ts(entry) -> float:
    retval = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
    return retval


def _length(x) -> int:
    retval = 0
    if isinstance(x, str):
        retval = len(x)
    elif isinstance(x, list):
        retval = sum(_length(i) for i in x)
    elif isinstance(x, dict):
        retval = sum(_length(v) for v in x.values())
    return retval


def threads(path: str) -> list[dict]:
    """The transcript's threads, each {paced: a person paces it, requests: [...]}."""
    found: dict[str, dict] = {}
    seen: dict[str, dict] = {}
    before: dict[str, float] = {}
    opening: dict[str, int] = {}            # characters in the messages before the first reply
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue                    # a line cut off by a crash
            if not e.get("timestamp") or e.get("type") not in ("user", "assistant", "attachment"):
                continue
            agent = e.get("agentId") or ("side" if e.get("isSidechain") else "")
            if e["type"] != "assistant":
                before[agent] = _ts(e)
                if agent not in found:
                    content = (e.get("message") or {}).get("content") if e["type"] == "user" else e.get("attachment")
                    opening[agent] = opening.get(agent, 0) + _length(content)
                continue
            m = e.get("message") or {}
            u = m.get("usage") or {}
            if "input_tokens" not in u or m.get("model") == "<synthetic>":
                continue
            split = u.get("cache_creation") or {}
            w5 = split.get("ephemeral_5m_input_tokens") or 0
            w1 = split.get("ephemeral_1h_input_tokens")
            if w1 is None:
                w1 = u.get("cache_creation_input_tokens") or 0
            old = seen.get(m.get("id"))
            if old is not None:             # one response is several entries; the last has the final output
                old["out"] = max(old["out"], u.get("output_tokens") or 0)
                continue
            r = {"ts": before.get(agent, _ts(e)), "model": m["model"], "speed": u.get("speed"),
                 "geo": u.get("inference_geo"), "inp": u["input_tokens"],
                 "read": u.get("cache_read_input_tokens") or 0, "w1": w1, "w5": w5,
                 "out": u.get("output_tokens") or 0}
            seen[m.get("id")] = r
            t = found.setdefault(agent, {"paced": not agent and e.get("entrypoint") != "sdk-cli", "requests": [],
                                         "opening": opening.get(agent, 0) / CHARS_PER_TOKEN})
            t["requests"].append(r)
    retval = list(found.values())
    return retval


def usd(r: dict, table) -> float | None:
    geo = r["geo"] if r["geo"] != "not_available" else ""
    rates = table.rates(r["model"], speed=r["speed"], geo=geo,
                        prompt_tokens=r["inp"] + r["read"] + r["w1"] + r["w5"])
    if rates is None:
        return None
    retval = (r["inp"] * rates.input + r["read"] * rates.read + r["w5"] * rates.write_5m
              + r["w1"] * rates.write_1h + r["out"] * rates.output) / 1e6
    return retval


def blind(requests: list[dict]) -> list[dict]:
    """What the cache model says "off" bills, given only prompt sizes, times and the first request."""
    out = []
    prev = None
    base = requests[0]["read"]
    for r in requests:
        cached = r["read"] + r["w1"] + r["w5"]
        ttl = SHORT_S if r["w5"] and not r["w1"] else LONG_S
        if prev is None:
            read = r["read"]
        elif r["model"] != prev["model"] or cached < HIT * prev["cached"] or r["ts"] - prev["ts"] > prev["ttl"]:
            read = min(base, cached)
        else:
            read = min(prev["cached"], cached)
        write = cached - read
        out.append(dict(r, read=read, w1=write if ttl == LONG_S else 0, w5=write if ttl == SHORT_S else 0))
        prev = {"cached": cached, "ts": r["ts"], "model": r["model"], "ttl": ttl}
    return out


def _ping(r: dict, n: int) -> dict:
    retval = dict(r, inp=0, read=n * (r["read"] + r["w1"] + r["w5"]), w1=0, w5=0, out=0)
    return retval


def _split_first(thread: dict) -> tuple[float, float]:
    """(tokens of the system prompt and tools, message tokens the first request wrote).

    Usage does not separate them, so the second is estimated from the first prompt's length.
    """
    first = thread["requests"][0]
    messages = min(thread["opening"], first["w1"])
    retval = (first["read"] + first["w1"] + first["w5"] - messages, messages)
    return retval


def apply(mode: str, thread: dict) -> tuple[list[dict], dict]:
    """(rows as the mode would bill them, {requests whose cache was lost or kept by the mode})."""
    parts = mode.split("+")
    short = "short!" in parts or ("short" in parts and not thread["paced"])
    warm = next((int(p[4:]) for p in parts if re.fullmatch(r"warm\d+", p)), 0) if thread["paced"] else 0
    keep = next((int(p[4:]) for p in parts if re.fullmatch(r"keep\d+", p)), 0) if thread["paced"] else 0
    short = short and not keep
    base, opening = _split_first(thread)
    rows, note = [], {"lost": 0, "kept": 0, "pings": 0}
    prev, live_short = None, short
    for r in thread["requests"]:
        new = dict(r)
        long_writes = r["w1"] > 0 or r["w5"] == 0
        if prev is None or not long_writes:
            if prev is None and (live_short or keep):       # the system prompt's markers stay at 1h
                new["w5"], new["w1"] = r["w5"] + opening, r["w1"] - opening
            rows.append(new)
            prev = r
            continue
        gap = r["ts"] - prev["ts"]
        cached, was = r["read"] + r["w1"] + r["w5"], prev["read"] + prev["w1"] + prev["w5"]
        full_hit = r["read"] >= HIT * was
        if live_short:
            if gap > SHORT_S:
                if full_hit:                 # the hour-long entry would have hit; the short one has gone
                    new["read"] = min(base, cached)
                    new["w1"] = cached - new["read"]
                    note["lost"] += 1
                live_short = False
            else:
                new["w5"], new["w1"] = r["w1"] + r["w5"], 0
        if keep:
            n = min(keep, int(gap // KEEP_S))
            if n:
                rows.append(_ping(prev, n))
                note["pings"] += n
            if full_hit and gap > n * KEEP_S + SHORT_S:
                new["read"] = min(base, cached)
                note["lost"] += 1
            new["w5"], new["w1"] = cached - new["read"], 0
        if warm and gap > PING_S:
            n = min(warm, int(gap // PING_S))
            rows.append(_ping(prev, n))
            note["pings"] += n
            grew = cached >= HIT * was and r["model"] == prev["model"]
            if not full_hit and gap > LONG_S and grew and gap <= n * PING_S + LONG_S:
                new["read"] = min(was, cached)
                new["w1"], new["w5"] = cached - new["read"], 0
                note["kept"] += 1
        rows.append(new)
        prev = r
    if (warm or keep) and prev is not None and prev["w1"] + prev["read"] > 0:
        rows.append(_ping(prev, warm or keep))
        note["pings"] += warm or keep
    return rows, note


def price(path: str, modes: list[str], table) -> dict:
    ts = threads(path)
    total = {"requests": 0, "unpriced": 0, "billed": 0.0, "blind": 0.0, "long_write": 0, "gap5_60": 0, "gap60": 0,
             "headless_or_agent_requests": 0, "modes": {m: {"usd": 0.0, "lost": 0, "kept": 0, "pings": 0} for m in modes}}
    for t in ts:
        n = len(t["requests"])
        t["requests"] = [r for r in t["requests"] if usd(r, table) is not None]
        total["unpriced"] += n - len(t["requests"])
        if not t["requests"]:
            continue
        total["requests"] += len(t["requests"])
        if not t["paced"]:
            total["headless_or_agent_requests"] += len(t["requests"])
        for a, b in zip(t["requests"], t["requests"][1:]):
            gap = b["ts"] - a["ts"]
            total["gap5_60"] += SHORT_S < gap <= LONG_S
            total["gap60"] += gap > LONG_S
        total["long_write"] += sum(r["w1"] for r in t["requests"])
        total["billed"] += sum(usd(r, table) for r in t["requests"])
        total["blind"] += sum(usd(r, table) for r in blind(t["requests"]))
        for m in modes:
            rows, note = apply(m, t)
            total["modes"][m]["usd"] += sum(usd(r, table) for r in rows)
            for k, v in note.items():
                total["modes"][m][k] += v
    return total


def _show(name: str, t: dict, modes: list[str]) -> None:
    b = t["billed"]
    err = f"{(t['blind'] / b - 1) * 100:+.1f}%" if b else "-"
    cells = "".join(f"{t['modes'][m]['usd']:>10.3f} {t['modes'][m]['usd'] / b if b else 0:>5.2f}x" for m in modes)
    print(f"{name:10}{t['requests']:>6}{t['gap5_60']:>7}{t['gap60']:>6}{b:>10.3f}{err:>8}{cells}   {t['unpriced']}")


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--json"]
    modes, paths = args[0].split(","), args[1:]
    for m in modes:
        if not all(re.fullmatch(r"off|short!?|(warm|keep)\d+", p) for p in m.split("+")):
            sys.exit(f"unknown mode {m}")
    table = PRICES.current()
    results = {p: price(p, modes, table) for p in paths}
    if "--json" in sys.argv:
        print(json.dumps(results))
        return
    print(f"{'session':10}{'reqs':>6}{'5-60m':>7}{'>60m':>6}{'billed $':>10}{'model':>8}"
          + "".join(f"{m:>17}" for m in modes) + "   unpriced")
    whole = None
    for p, t in results.items():
        _show(os.path.basename(p)[:8], t, modes)
        if whole is None:
            whole = json.loads(json.dumps(t))
            continue
        for k, v in t.items():
            if k != "modes":
                whole[k] += v
        for m in modes:
            for k, v in t["modes"][m].items():
                whole["modes"][m][k] += v
    if len(results) > 1:
        _show("all", whole, modes)


if __name__ == "__main__":
    main()
