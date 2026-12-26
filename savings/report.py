"""Read path: price the recorded rows, with the optimizer on (as billed) and off.

For every request that can be compared, the cost with the optimizer off is
computed from the same billed usage, with the removed content put back and
fetched-back content taken out:

    off prompt X = billed prompt P + removed D − fetched-back F

warm / rewrite   off reads everything the previous off prompt had cached,
                 writes only the rest
lapse            the short cache entry the optimizer asked for expired in a pause
                 the client's own would have survived: as warm / rewrite
cold / start     off reads what was read, writes the rest (the cache was cold
                 for both; assumes what was read precedes the first trimmed
                 message, as it does when only the system prompt and tools
                 were still cached)
bridged          keep-warm re-reads kept the cache alive: off reads only the system
                 prompt and tools (another session may have kept those cached),
                 and writes the rest
fetch round trip a request that exists only because the previous reply
                 fetched content back costs nothing with the optimizer off,
                 and that reply's output is charged too

Where the optimizer replaced the client's 1h cache markers with 5m ones, off
writes at the 1h rate.

A keep-warm re-read costs what was billed for it; off has nothing in its place.

net = off − on. It is split into lines that add up to it exactly:

    reads avoided     removed content not read from the cache
    writes avoided    removed content not written to the cache (cold
                      requests, and new content trimmed before its first send)
    cache rewrites    content written again because a trim broke the cache
    cache lifetime    5m writes instead of the client's 1h ones, less the prompts
                      written again after a pause only the 1h entry survives
    keep-warm         messages read, not written again, after a pause the
                      re-reads bridged, less the cost of every re-read
    fetch-backs       fetched-back content read, written, and its round trips
    price tiers       the off prompt priced in another tier (Haiku 5.5's
                      long-prompt rate) or a mix of 5m/1h writes

Only the input side is compared: the replies are assumed the same, except the
replies that only fetched content back.

A request is left out, and counted with the reason, when it can't be priced,
the cache missed for an unknown reason, it can't be paired with the previous
request, something it removed has no known size, or the off prompt had grown
past the point where the client would have compacted (from then on the two
timelines are different conversations; those requests are counted as context
gained instead).
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from dataclasses import dataclass, field

from pricing.prices import PriceTable

from .fit import FEATURES, Fit, fit_model

LINES = ("reads", "writes", "rewrites", "lifetime", "keep_warm", "fetch", "tiers")
LINE_LABELS = {
    "reads": "reads avoided",
    "writes": "writes avoided",
    "rewrites": "cache rewrites caused",
    "lifetime": "cache lifetime",
    "keep_warm": "keep-warm",
    "fetch": "fetch-backs",
    "tiers": "price tiers",
}
REASONS = {
    "unpriced": "not priced (not answered by Anthropic, or a model or region the price table lacks)",
    "reread_unpriced": "keep-warm re-reads of a model or region the price table lacks",
    "unmeasured": "could not be paired with the previous request",
    "miss": "the cache missed for an unknown reason",
    "unsized": "something it removed has no known size",
    "no_fit": "too few ordinary requests yet to size this model's content",
    "past_limit": "the conversation would already have compacted with the optimizer off",
}


def _vec(r: dict, prefix: str, think: bool = True, fetch: bool = False) -> list[float]:
    if fetch:
        return [r[prefix + "chars"], r[prefix + "pixels"], r[prefix + "out"], r[prefix + "think"], r[prefix + "rounds"]]
    return [r[prefix + "chars"], r[prefix + "pixels"], 0, r[prefix + "think"] if think else 0, 0]


# Stands in for a model without a fit: sizes only rows where nothing was removed or fetched back.
NO_FIT = Fit(model="", n=0, coef=[None] * len(FEATURES), cov=[])


def _add(a, b, k=1.0):
    return [x + k * y for x, y in zip(a, b)]


ZERO5 = [0.0] * 5


@dataclass
class Totals:
    requests: int = 0
    compared: int = 0
    on_all: float = 0.0           # billed input-side cost of every priced request
    on_compared: float = 0.0
    off_compared: float = 0.0
    lines: dict = field(default_factory=lambda: {k: 0.0 for k in LINES})
    grads: dict = field(default_factory=dict)          # model -> d(net)/d(coef), for the ± band
    excluded: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0.0]))   # reason -> [n, on $]
    by_optimizer: dict = field(default_factory=lambda: defaultdict(float))
    fetch_calls: int = 0
    mismatch: int = 0
    past_limit_segments: set = field(default_factory=set)
    peak_removed: float = 0.0

    @property
    def net(self) -> float:
        return self.off_compared - self.on_compared


@dataclass
class Report:
    totals: Totals
    sigma: float
    fits: dict
    limits: dict
    prices: str
    built_at: float

    def as_dict(self) -> dict:
        t = self.totals
        return {
            "net": t.net, "sigma": self.sigma,
            "on_compared": t.on_compared, "off_compared": t.off_compared, "on_all": t.on_all,
            "lines": [{"key": k, "label": LINE_LABELS[k], "usd": v} for k, v in t.lines.items()
                      if k != "tiers" or abs(v) >= 0.005],
            "requests": t.requests, "compared": t.compared,
            "excluded": [{"reason": REASONS[k], "requests": n, "usd": c}
                         for k, (n, c) in sorted(t.excluded.items(), key=lambda kv: -kv[1][0])],
            "by_optimizer": dict(sorted(t.by_optimizer.items(), key=lambda kv: kv[1])),
            "context": {"segments_past_limit": len(t.past_limit_segments),
                        "requests_past_limit": t.excluded.get("past_limit", [0, 0])[0],
                        "peak_removed_tokens": int(t.peak_removed)},
            "fetch_calls": t.fetch_calls, "mismatch": t.mismatch,
            "fits": {m: {"n": f.n, "rel_error": f.rel_error, "documented": sorted(f.documented),
                         "chars_per_token": (1 / f.coef[0]) if f.coef[0] else None}
                     for m, f in self.fits.items()},
            "limits": self.limits, "prices": self.prices,
        }


def compaction_limits(segments: dict, prices: PriceTable) -> dict[str, tuple[int, str]]:
    """Per model: the prompt size at which the client compacts, and where that comes from."""
    seen: dict[str, int] = {}
    for s in segments.values():
        if s.get("closed") == "compaction" and s.get("model"):
            seen[s["model"]] = max(seen.get(s["model"], 0), int(s.get("max_p") or 0))
    out = {}
    for model in {s.get("model") for s in segments.values() if s.get("model")}:
        if model in seen:
            out[model] = (seen[model], "largest prompt before a compaction")
        else:
            w = prices.context_window(model)
            out[model] = (w, "context window") if w else (None, "unknown")
    return out


def build(rows: list[dict], segments: dict, prices: PriceTable, since: float = 0.0,
          rereads: list[dict] = ()) -> Report:
    by_model_calib = defaultdict(list)
    for r in rows:
        if r["calib"]:
            by_model_calib[r["model"]].append(r)
    fits: dict[str, Fit] = {}
    for model, rs in by_model_calib.items():
        f = fit_model(model, rs)
        if f is not None:
            fits[model] = f
    limits = compaction_limits(segments, prices)

    t = Totals()
    by_segment = defaultdict(list)
    for r in rows:
        by_segment[r["segment"]].append(r)

    for seg_id, rs in by_segment.items():
        prev = None                     # previous row of this segment, with its sizes in tokens
        past_limit = False
        for r in rs:
            cur = _row(r, prev, fits, limits, prices, past_limit)
            past_limit = cur["past_limit"]
            if r["ts"] >= since:
                _accumulate(t, r, cur, seg_id)
            prev = cur

    for r in rereads:
        if r["ts"] >= since:
            _add_reread(t, _billed(r, prices)[1])

    sigma = math.sqrt(sum(fits[m].variance(g) for m, g in t.grads.items() if m in fits))
    return Report(totals=t, sigma=sigma, fits=fits, limits={m: {"tokens": v[0], "source": v[1]}
                                                             for m, v in limits.items()},
                  prices=prices.describe(), built_at=time.time())


def _billed(r: dict, prices: PriceTable):
    """(rates, input-side cost) of a request or re-read; (None, None) if the table can't price it."""
    P = r["input"] + r["read"] + r["w1h"] + r["w5m"]
    rates = prices.rates(r["model"], speed=r["speed"], geo=r["geo"], prompt_tokens=P)
    cost = None
    if rates is not None:
        cost = (r["input"] * rates.input + r["read"] * rates.read
                + r["w1h"] * rates.write_1h + r["w5m"] * rates.write_5m) / 1e6
    retval = (rates, cost)
    return retval


def _add_reread(t: Totals, cost: float | None) -> None:
    """A re-read is all cost: with keep-warm off it would not exist."""
    if cost is None:
        t.excluded["reread_unpriced"][0] += 1
        return
    t.on_all += cost
    t.on_compared += cost
    t.lines["keep_warm"] -= cost


def _row(r, prev, fits, limits, prices, past_limit) -> dict:
    """Everything about one row: billed cost, and the comparison if it can be made."""
    rates, on = _billed(r, prices) if r["priced"] else (None, None)
    out = {"r": r, "past_limit": past_limit, "reason": None, "on": on, "sizes": None}
    P = r["input"] + r["read"] + r["w1h"] + r["w5m"]

    kind = r["kind"]
    if kind == "unmeasured":
        out["reason"] = "unmeasured"
        return out

    # Sizes in tokens (needed by the next row too, so computed even for rows left out).
    # ttl_off is NULL on rows recorded before it was kept; those are reported as they were then.
    legacy = r["ttl_off"] is None
    fit = fits.get(r["model"]) or (None if legacy else NO_FIT)
    v_do = [r["do_chars"], r["do_pixels"], 0, r["do_think"], 0]
    v_dn = [r["dn_chars"], r["dn_pixels"], 0, 0, 0]
    v_f = [r["f_chars"], r["f_pixels"], r["f_out"], r["f_think"], r["f_rounds"]]
    v_fn = [r["fn_chars"], r["fn_pixels"], r["fn_out"], r["fn_think"], r["fn_rounds"]]
    unsized = (r["do_unknown"] or r["do_think_unknown"] or r["dn_unknown"] or r["f_unknown"])
    sizes = None
    if fit is not None and not unsized:
        tok = [fit.tokens(v) for v in (v_do, v_dn, v_f, v_fn)]
        if None not in tok:
            sizes = {"do": tok[0], "dn": tok[1], "f": tok[2], "fn": tok[3],
                     "v_do": v_do, "v_dn": v_dn, "v_f": v_f, "v_fn": v_fn}
    out["sizes"] = sizes

    if sizes is not None:
        X = P + sizes["do"] + sizes["dn"] - sizes["f"]
        out["removed"] = sizes["do"] + sizes["dn"]
        limit = limits.get(r["model"], (None, ""))[0]
        if limit and X > limit:
            out["past_limit"] = True
    if out["past_limit"]:
        out["reason"] = "past_limit"
        return out
    if rates is None:
        out["reason"] = "unpriced"
        return out
    if kind == "miss":
        out["reason"] = "miss"
        return out
    if fit is None or (fit is NO_FIT and sizes is None):
        out["reason"] = "no_fit"
        return out
    if sizes is None or (kind in ("warm", "rewrite", "lapse") and (prev is None or prev["sizes"] is None)):
        out["reason"] = "unsized"
        return out

    # Every line but cache lifetime is priced at the client's own write rate.
    ttl_off = r["ttl"] if legacy else r["ttl_off"]
    shortened = ttl_off > r["ttl"]
    pw = rates.write_1h if ttl_off == 3600 else rates.write_5m
    pr = rates.read
    X = P + sizes["do"] + sizes["dn"] - sizes["f"]
    off_rates = prices.rates(r["model"], speed=r["speed"], geo=r["geo"], prompt_tokens=int(X)) or rates
    pw_off = off_rates.write_1h if ttl_off == 3600 else off_rates.write_5m

    def off_writes(tokens):
        """Cost x 1e6 of the off prompt's writes: the billed ones at the client's
        lifetimes, and the difference in size at the lifetime of its messages."""
        retval = tokens * pw_off
        if not legacy:
            w5m_rate = pw_off if shortened else off_rates.write_5m
            retval = (r["w1h"] * off_rates.write_1h + r["w5m"] * w5m_rate
                      + (tokens - r["w1h"] - r["w5m"]) * pw_off)
        return retval

    # Each line as (scalar $, gradient over the fit's coefficients in $ per unit).
    lines = {k: [0.0, list(ZERO5)] for k in LINES}

    def add(line, usd_per_token, vec):
        lines[line][1] = _add(lines[line][1], vec, usd_per_token / 1e6)

    if shortened:
        lines["lifetime"][0] = r["w5m"] * (rates.write_1h - rates.write_5m) / 1e6

    if kind in ("warm", "rewrite", "lapse"):
        ps = prev["sizes"]
        L = max(0, r["c_prev"] - r["read"])
        d_prev = ps["do"] + ps["dn"]
        v_dprev = _add(ps["v_do"], ps["v_dn"])
        read_off = r["read"] + L + d_prev - ps["f"]
        w_off = X - read_off - r["input"]
        off = (r["input"] * off_rates.input + read_off * off_rates.read + off_writes(w_off)) / 1e6
        add("reads", pr, v_do)
        add("fetch", -pr, ps["v_f"])
        add("writes", pw, v_dn)
        add("fetch", -pw, v_fn)
        # Rewrites: of the L tokens the cache lost, those newly removed are simply gone;
        # the rest were written again. After a lapse that is the short lifetime's doing,
        # whatever else changed: there was no entry left for a trim to break.
        lost = "lifetime" if kind == "lapse" else "rewrites"
        lines[lost][0] -= L * (pw - pr) / 1e6
        add(lost, pw - pr, _add(v_do, v_dprev, -1.0))
    else:   # cold, start, bridged
        read_off = min(r["read"], r["ctx_tokens"]) if kind == "bridged" else r["read"]
        off = (r["input"] * off_rates.input + read_off * off_rates.read
               + off_writes(X - read_off - r["input"])) / 1e6
        lines["keep_warm"][0] = (r["read"] - read_off) * (pw - pr) / 1e6
        add("writes", pw, _add(v_do, v_dn))
        add("fetch", -pw, v_f)

    if r["fetch_only"]:
        # With the optimizer off this request would not exist, and neither would the
        # reply that asked for it: its whole cost, and that reply's output, are fetch-backs.
        f_rates = prices.rates(r["fetch_model"], speed=r["fetch_speed"], geo=r["geo"]) or rates
        off = -r["fetch_out"] * f_rates.output / 1e6
        lines = {k: [0.0, list(ZERO5)] for k in LINES}
        lines["fetch"][0] = off - out["on"]

    fit_coef = fit.coef
    def value(line):
        s, g = lines[line]
        return s + sum(c * x for c, x in zip(fit_coef, g) if x)
    explained = sum(value(k) for k in LINES if k != "tiers")
    lines["tiers"][0] = (off - out["on"]) - explained
    opt_tokens = {}
    for name, a in (r.get("attrib") or {}).items():
        if not a[2] and not a[4]:                       # no unknown parts
            tok = fit.tokens([a[0], a[1], 0, a[3], 0])
            if tok and tok > 0:
                opt_tokens[name] = tok
    out.update(off=off, lines=lines, value=value, opt_tokens=opt_tokens)
    return out


def _accumulate(t: Totals, r: dict, cur: dict, seg_id: str) -> None:
    t.requests += 1
    if r["mismatch"]:
        t.mismatch += 1
    t.fetch_calls += r["fn_calls"]
    if cur["on"] is not None:
        t.on_all += cur["on"]
    if cur.get("removed"):
        t.peak_removed = max(t.peak_removed, cur["removed"])
    if cur["reason"]:
        e = t.excluded[cur["reason"]]
        e[0] += 1
        e[1] += cur["on"] or 0.0
        if cur["reason"] == "past_limit":
            t.past_limit_segments.add(seg_id)
        return
    t.compared += 1
    t.on_compared += cur["on"]
    t.off_compared += cur["off"]
    t.grads.setdefault(r["model"], list(ZERO5))
    for k in LINES:
        t.lines[k] += cur["value"](k)
        t.grads[r["model"]] = _add(t.grads[r["model"]], cur["lines"][k][1])
    _split_by_optimizer(t, r, cur)


def _split_by_optimizer(t: Totals, r: dict, cur: dict) -> None:
    """Share the removal lines among the optimizers by the tokens each removed (approximate:
    a rewrite is caused by what moved, not by everything removed)."""
    weights = cur.get("opt_tokens") or {}
    total = sum(weights.values())
    if total <= 0:
        return
    share = sum(cur["value"](k) for k in ("reads", "writes", "rewrites"))
    for name, w in weights.items():
        t.by_optimizer[name] += share * w / total
