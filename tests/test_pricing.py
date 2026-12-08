"""The price table: parsing Anthropic's pricing page, and the fallbacks when it can't be read."""

import json
from pathlib import Path

import pytest

from pricing import prices
from pricing.prices import PriceBook, PricingParseError, parse_pricing_page

SNAPSHOT = json.loads(prices.SNAPSHOT_PATH.read_text())

PAGE = """\
## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Opus 5.5 | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok<sup>1</sup> | $20 / MTok |
| Claude Sonnet 5.5 | $2 / MTok | $2.50 / MTok | $4 / MTok | $0.10 / MTok | $10 / MTok |
| Claude Fable 5.2 | $8 / MTok | $10 / MTok | $16 / MTok | $0.20 / MTok | $40 / MTok |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |
| Claude Haiku 4.5 | $1 / MTok | $1.25 / MTok | $2 / MTok | $0.10 / MTok | $5 / MTok |

### Fast mode pricing

| Model | Input | Output |
| :---- | :---- | :---- |
| Claude Opus 5.5 | $8 / MTok | $40 / MTok |

### Data residency pricing

For Claude Opus 4.6 and newer models, specifying US-only inference via the `inference_geo` parameter incurs a 1.1x multiplier on all token pricing categories.
"""


def test_parses_every_column():
    models, us = parse_pricing_page(PAGE)
    opus = models["claude-opus-5-5"].standard
    assert (opus.input, opus.write_5m, opus.write_1h, opus.read, opus.output) == (4, 5, 8, 0.2, 20)
    assert us == 1.1


def test_haiku_long_prompt_row_is_its_own_tier():
    models, _ = parse_pricing_page(PAGE)
    h = models["claude-haiku-5-5"]
    assert h.standard.input == 0.10 and h.long.input == 0.50 and h.long_threshold == 100_000


def test_fast_mode_cache_rates_keep_the_models_multipliers():
    models, _ = parse_pricing_page(PAGE)
    fast = models["claude-opus-5-5"].fast
    assert (fast.input, fast.output) == (8, 40)
    assert fast.read == pytest.approx(0.4) and fast.write_1h == pytest.approx(16)


@pytest.mark.parametrize("broken", [
    PAGE.replace("| Model | Base input tokens", "| Model name | Base input tokens"),      # table renamed
    PAGE.replace("$0.20 / MTok<sup>1</sup>", "$9 / MTok"),                                 # read > input
    PAGE.replace("1.1x multiplier", "a multiplier"),                                       # residency rule gone
    PAGE.replace("| Claude Opus 5.5 | $8 / MTok | $40 / MTok |", "| Claude Opus 9 | $8 / MTok | $40 / MTok |"),
])
def test_a_page_that_changed_shape_is_rejected(broken):
    with pytest.raises(PricingParseError):
        parse_pricing_page(broken)


def test_lookup():
    table = PriceBook(cache_path=Path("/nonexistent"), snapshot_path=prices.SNAPSHOT_PATH).current()
    assert table.source == "shipped table"
    assert table.rates("claude-opus-5-5").read == 0.2
    assert table.rates("claude-haiku-4-5-20251001").input == 1.0        # dated id
    assert table.rates("claude-haiku-5-5", prompt_tokens=150_000).input == 0.5
    assert table.rates("claude-haiku-5-5", prompt_tokens=100_000).input == 0.1
    assert table.rates("claude-opus-5-5", geo="us").input == pytest.approx(4.4)
    assert table.rates("claude-opus-5-5", speed="fast").input == 8
    assert table.rates("claude-sonnet-5-5", speed="fast") is None       # no fast mode: unpriced
    assert table.rates("claude-opus-5-5", geo="eu") is None             # no documented rule: unpriced
    assert table.rates("claude-unknown-9") is None                      # never priced as another model


def test_fetch_failure_keeps_the_offline_table(tmp_path):
    book = PriceBook(cache_path=tmp_path / "prices.json", snapshot_path=prices.SNAPSHOT_PATH)
    def fail(url):
        raise OSError("offline")
    book.load(fetch=fail)
    assert book.current().source == "shipped table" and book.version == 0


def test_a_good_fetch_replaces_the_table_and_is_saved(tmp_path):
    cache = tmp_path / "prices.json"
    book = PriceBook(cache_path=cache, snapshot_path=prices.SNAPSHOT_PATH)
    book.load(fetch=lambda url: PAGE)
    assert book.current().source == "official page" and book.version == 1
    # Context windows come from the shipped table, not the page.
    assert book.current().context_window("claude-opus-5-5") == 1_000_000
    again = PriceBook(cache_path=cache, snapshot_path=prices.SNAPSHOT_PATH).current()
    assert again.source == "saved copy" and again.rates("claude-sonnet-5-5").read == 0.1


def test_a_corrupt_saved_copy_falls_back_to_the_shipped_table(tmp_path):
    cache = tmp_path / "prices.json"
    cache.write_text("{not json")
    assert PriceBook(cache_path=cache, snapshot_path=prices.SNAPSHOT_PATH).current().source == "shipped table"


def test_the_shipped_table_parses_and_covers_current_models():
    table = PriceBook(cache_path=Path("/nonexistent"), snapshot_path=prices.SNAPSHOT_PATH).current()
    for m in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-haiku-5-5"):
        assert table.rates(m) is not None and table.context_window(m)
