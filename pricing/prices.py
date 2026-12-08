"""Anthropic list prices per model, read from the official pricing page.

One fetch at startup, in the background. If it fails, or the page no longer
parses the way it did, the last good copy is used, then the table shipped
with the build. Every price table says where it came from and when, and the
caller shows that; a model the table does not list is unpriced, never priced
as some other model.

Everything the page states as a rule is applied as stated:
  * cache hits, 5-minute and 1-hour cache writes have their own columns;
  * Claude Haiku 5.5 has a second row for prompts over a threshold, and a
    request is priced by its own prompt length;
  * fast mode lists input and output; "prompt caching multipliers apply on top
    of fast mode pricing", so its cache rates keep the model's ratios;
  * US-only inference (usage.inference_geo == "us") multiplies every rate.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import paths

logger = logging.getLogger("voitta-desktop.pricing")

PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
SNAPSHOT_PATH = Path(__file__).with_name("snapshot.json")
CACHE_PATH = paths.CACHE_DIR / "prices.json"    # under VOITTA_DESKTOP_HOME when set (tests)
FETCH_TIMEOUT_S = 20

_MODEL_HEADER = ("| Model | Base input tokens | 5m cache writes | 1h cache writes "
                 "| Cache hits and refreshes | Output tokens |")
_FAST_HEADER = "| Model | Input | Output |"
_PRICE_RE = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s*(?:USD\s*)?/\s*MTok")
_TIER_RE = re.compile(r"for prompts (up to|over) ([0-9,]+) tokens")
_GEO_RE = re.compile(r"`inference_geo`[^\n]*?([0-9]+(?:\.[0-9]+)?)x multiplier")
_DATED_ID_RE = re.compile(r"-[0-9]{8}$")


class PricingParseError(ValueError):
    """The pricing page did not have the shape this parser expects."""


@dataclass(frozen=True)
class Rates:
    """USD per million tokens."""
    input: float
    write_5m: float
    write_1h: float
    read: float
    output: float

    def scaled(self, k: float) -> "Rates":
        return Rates(*(v * k for v in (self.input, self.write_5m, self.write_1h, self.read, self.output)))


@dataclass(frozen=True)
class ModelPrice:
    standard: Rates
    long: Rates | None = None          # prompts over long_threshold tokens
    long_threshold: int | None = None
    fast: Rates | None = None


@dataclass(frozen=True)
class PriceTable:
    models: dict[str, ModelPrice]
    us_multiplier: float
    context_windows: dict[str, int]
    source: str                        # "official page" | "saved copy" | "shipped table"
    fetched_at: float                  # when the page these prices come from was read

    def describe(self) -> str:
        when = time.strftime("%b %-d %H:%M", time.localtime(self.fetched_at))
        if self.source == "official page":
            return f"official pricing page, read {when}"
        return f"{self.source} of the official pricing page, read {when} (could not read it now)"

    def lookup(self, model: str) -> ModelPrice | None:
        """Prices for a model id; a dated id (…-20251001) is the same model."""
        if not model:
            return None
        return self.models.get(model) or self.models.get(_DATED_ID_RE.sub("", model))

    def rates(self, model: str, *, speed: str | None = None, geo: str | None = None,
              prompt_tokens: int = 0) -> Rates | None:
        """The rates one request is billed at, or None if this table can't price it."""
        mp = self.lookup(model)
        if mp is None:
            return None
        if speed == "fast":
            if mp.fast is None:
                return None
            r = mp.fast
        elif mp.long is not None and mp.long_threshold is not None and prompt_tokens > mp.long_threshold:
            r = mp.long
        else:
            r = mp.standard
        if geo == "us":
            r = r.scaled(self.us_multiplier)
        elif geo not in (None, "", "global"):
            return None
        return r

    def context_window(self, model: str) -> int | None:
        return self.context_windows.get(model) or self.context_windows.get(_DATED_ID_RE.sub("", model or ""))


# ── Parsing ─────────────────────────────────────────────────────────────────

def _model_id(name: str) -> str:
    """'Claude Opus 5.5' -> 'claude-opus-5-5' (the API's id form)."""
    name = name.strip()
    if not name.startswith("Claude "):
        raise PricingParseError(f"unexpected model name {name!r}")
    return "claude-" + name[len("Claude "):].lower().replace(" ", "-").replace(".", "-")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _price(cell: str) -> float:
    m = _PRICE_RE.search(cell)
    if not m:
        raise PricingParseError(f"no price in {cell!r}")
    return float(m.group(1))


def _table_rows(md: str, header: str, after: str | None = None) -> list[list[str]]:
    """Data rows of the first table with this exact header (after a heading, if given)."""
    start = 0
    if after is not None:
        start = md.find(after)
        if start < 0:
            raise PricingParseError(f"heading {after!r} not found")
    i = md.find(header, start)
    if i < 0:
        raise PricingParseError(f"table {header!r} not found")
    lines = md[i:].split("\n")
    rows = []
    for line in lines[2:]:                       # header, separator
        if not line.startswith("|"):
            break
        rows.append(_cells(line))
    if not rows:
        raise PricingParseError(f"table {header!r} is empty")
    return rows


def _check(rates: Rates, what: str) -> None:
    if not (0 < rates.read < rates.input < rates.write_5m < rates.write_1h and rates.output > rates.input):
        raise PricingParseError(f"implausible rates for {what}: {rates}")


def parse_pricing_page(md: str) -> tuple[dict[str, ModelPrice], float]:
    """(prices per model id, US-only multiplier) from the pricing page's Markdown."""
    standard: dict[str, Rates] = {}
    long: dict[str, tuple[Rates, int]] = {}
    for cells in _table_rows(md, _MODEL_HEADER):
        if len(cells) != 6:
            raise PricingParseError(f"model row has {len(cells)} cells: {cells}")
        name, _, qualifier = cells[0].partition(" (")
        mid = _model_id(name)
        rates = Rates(input=_price(cells[1]), write_5m=_price(cells[2]), write_1h=_price(cells[3]),
                      read=_price(cells[4]), output=_price(cells[5]))
        _check(rates, mid)
        tier = _TIER_RE.search(qualifier)
        if tier and tier.group(1) == "over":
            long[mid] = (rates, int(tier.group(2).replace(",", "")))
        elif mid in standard:
            raise PricingParseError(f"{mid} listed twice")
        else:
            standard[mid] = rates
    if len(standard) < 5:
        raise PricingParseError(f"only {len(standard)} models in the price table")

    fast: dict[str, Rates] = {}
    for cells in _table_rows(md, _FAST_HEADER, after="### Fast mode pricing"):
        if len(cells) != 3:
            raise PricingParseError(f"fast mode row has {len(cells)} cells: {cells}")
        mid = _model_id(cells[0].partition(" (")[0])
        base = standard.get(mid)
        if base is None:
            raise PricingParseError(f"fast mode lists {mid}, the price table doesn't")
        k = _price(cells[1]) / base.input
        r = Rates(input=_price(cells[1]), write_5m=base.write_5m * k, write_1h=base.write_1h * k,
                  read=base.read * k, output=_price(cells[2]))
        _check(r, f"{mid} fast")
        fast[mid] = r

    section = md.find("### Data residency pricing")
    m = _GEO_RE.search(md, section if section >= 0 else 0)
    if section < 0 or not m:
        raise PricingParseError("data residency multiplier not found")
    us = float(m.group(1))
    if not 1 < us <= 2:
        raise PricingParseError(f"implausible data residency multiplier {us}")

    for mid in long:
        if mid not in standard:
            raise PricingParseError(f"{mid} has a long-prompt row but no standard row")
    models = {mid: ModelPrice(standard=r,
                              long=long[mid][0] if mid in long else None,
                              long_threshold=long[mid][1] if mid in long else None,
                              fast=fast.get(mid))
              for mid, r in standard.items()}
    return models, us


# ── Serialisation (saved copy and shipped table share one format) ───────────

def _to_json(models: dict[str, ModelPrice], us: float, fetched_at: float) -> dict:
    return {"url": PRICING_URL, "fetched_at": fetched_at, "us_multiplier": us,
            "models": {mid: asdict(mp) for mid, mp in models.items()}}


def _from_json(data: dict) -> tuple[dict[str, ModelPrice], float, float]:
    def rates(d):
        return Rates(**d) if d else None
    models = {mid: ModelPrice(standard=rates(mp["standard"]), long=rates(mp.get("long")),
                              long_threshold=mp.get("long_threshold"), fast=rates(mp.get("fast")))
              for mid, mp in data["models"].items()}
    for mid, mp in models.items():
        _check(mp.standard, mid)
    return models, float(data["us_multiplier"]), float(data["fetched_at"])


def _snapshot() -> dict:
    return json.loads(SNAPSHOT_PATH.read_text())


# ── The current table ───────────────────────────────────────────────────────

class PriceBook:
    """Holds the price table in use; ``load`` replaces it once, in the background."""

    def __init__(self, cache_path: Path = CACHE_PATH, snapshot_path: Path = SNAPSHOT_PATH):
        self._cache_path = cache_path
        self._snapshot_path = snapshot_path
        self._lock = threading.Lock()
        self._table: PriceTable | None = None   # read on first use
        self.version = 0                  # bumped on every swap, for callers that cache results

    def current(self) -> PriceTable:
        with self._lock:
            if self._table is None:
                self._table = self._offline_table()
            return self._table

    def _set(self, table: PriceTable) -> None:
        with self._lock:
            self._table = table
            self.version += 1

    def _offline_table(self) -> PriceTable:
        snap = json.loads(self._snapshot_path.read_text())
        windows = {k: int(v) for k, v in snap.get("context_windows", {}).items()}
        try:
            models, us, at = _from_json(json.loads(self._cache_path.read_text()))
            return PriceTable(models, us, windows, "saved copy", at)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning("saved price table unreadable (%s); using the shipped one", e)
        models, us, at = _from_json(snap)
        return PriceTable(models, us, windows, "shipped table", at)

    def load(self, fetch=None) -> None:
        """Read the official page once; on any failure keep the offline table."""
        fetch = fetch or _fetch_page
        try:
            md = fetch(PRICING_URL)
            models, us = parse_pricing_page(md)
        except Exception as e:
            logger.warning("pricing page not used (%s); prices from the %s", e, self.current().source)
            return
        now = time.time()
        windows = self.current().context_windows
        self._set(PriceTable(models, us, windows, "official page", now))
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(_to_json(models, us, now), indent=1))
            tmp.replace(self._cache_path)
        except OSError as e:
            logger.warning("could not save the price table: %s", e)
        logger.info("prices read from the official page: %d models", len(models))

    def load_in_background(self) -> None:
        threading.Thread(target=self.load, name="pricing-load", daemon=True).start()


def _fetch_page(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "voitta-desktop"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status}")
        return resp.read().decode("utf-8")


PRICES = PriceBook()
