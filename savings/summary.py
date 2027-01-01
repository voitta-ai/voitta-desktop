"""One summary of the ledger for every display (Info tab, TUI status bar)."""

from __future__ import annotations


def summary(ledger, period: str = "7d") -> dict:
    """What the displays show. Never blocks: before the first report is built,
    ``state`` is "building"; without a ledger it is "unavailable"."""
    if ledger is None:
        return {"state": "unavailable", "period": period}
    rep = ledger.latest(period)
    if rep is None:
        return {"state": "building", "period": period}
    d = rep.as_dict()
    d.update(state="ready", period=period, dropped=ledger.dropped, failed=ledger.failed)
    return d


def short_line(s: dict) -> str:
    """'net −$12.30 ± $0.40 (7d)', for one-line displays."""
    if s.get("state") != "ready":
        return "measuring…" if s.get("state") == "building" else "not measured"
    if not s.get("compared") and not s.get("net"):
        return "nothing compared yet"
    net = s["net"]
    sign = "+" if net >= 0 else "−"
    band = f" ± ${s['sigma']:.2f}" if s.get("sigma", 0) >= 0.005 else ""
    word = "saved" if net >= 0 else "cost"
    return f"{word} {sign}${abs(net):.2f}{band} ({s['period']})"
