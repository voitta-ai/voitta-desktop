"""Regenerate pricing/snapshot.json, the price table shipped with the build.

Reads the official pricing page (or a saved copy given as an argument) with the
same parser the app uses, so the shipped table is never typed by hand.

    python scripts/update_price_snapshot.py                 # fetch the page
    python scripts/update_price_snapshot.py pricing.md      # use a saved copy

Context windows are not on the pricing page; they come from the models overview
(https://platform.claude.com/docs/en/about-claude/models/overview) and are kept
in CONTEXT_WINDOWS below. A model missing there has no known window.
"""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pricing.prices import PRICING_URL, SNAPSHOT_PATH, _fetch_page, _to_json, parse_pricing_page  # noqa: E402

CONTEXT_WINDOWS = {
    **{m: 1_000_000 for m in (
        "claude-fable-5-2", "claude-mythos-5-2", "claude-fable-5-1", "claude-mythos-5-1",
        "claude-fable-5", "claude-mythos-5", "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8",
        "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6",
        "claude-haiku-5-5")},
    "claude-haiku-4-5": 200_000,
}


def main() -> None:
    if len(sys.argv) > 1:
        md = Path(sys.argv[1]).read_text()
        read_at = os.path.getmtime(sys.argv[1])
    else:
        md = _fetch_page(PRICING_URL)
        read_at = time.time()
    models, us = parse_pricing_page(md)
    data = _to_json(models, us, read_at)
    data["context_windows"] = {m: w for m, w in sorted(CONTEXT_WINDOWS.items()) if m in models}
    missing = sorted(set(CONTEXT_WINDOWS) - set(models))
    SNAPSHOT_PATH.write_text(json.dumps(data, indent=1) + "\n")
    print(f"{SNAPSHOT_PATH}: {len(models)} models, US-only x{us}")
    if missing:
        print("context windows for models the page no longer lists:", ", ".join(missing))


if __name__ == "__main__":
    main()
