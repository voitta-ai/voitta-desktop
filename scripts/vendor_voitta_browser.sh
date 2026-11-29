#!/usr/bin/env bash
# Take a tested Voitta Browser build into this app: vendor/voitta-browser/ gets the release voitta-browser's
# publish.py makes (the extension's zip, the connector's wheel, latest.json naming both with their checksums), and
# pyproject.toml's `requires` and requirements.txt name the new wheel.
#
#   ./scripts/vendor_voitta_browser.sh ~/DEVEL/voitta-browser
#
# Run it after voitta-browser's `python tests/run_all.py` passed, from a clean checkout there (publish.py refuses
# uncommitted source). Then: .venv/bin/pip install -r requirements.txt, and ./scripts/build_app.sh (which checks the
# checksums and installs the new wheel into the bundle).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="${1:?usage: $0 <voitta-browser checkout>}"
DEST="$ROOT/vendor/voitta-browser"
[ -f "$SRC/publish.py" ] || { echo "error: $SRC is not a voitta-browser checkout (no publish.py)" >&2; exit 1; }
[ -f "$SRC/extension/dist-dev/manifest.json" ] || { echo "error: no tested build in $SRC/extension/dist-dev: run its tests/run_all.py" >&2; exit 1; }
rm -rf "$DEST"
python3 "$SRC/publish.py" --dist "$SRC/extension/dist-dev" --to-folder "$DEST"
WHEEL="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["connector"]["file"])' "$DEST/latest.json")"
case "$WHEEL" in voitta_browser-*-py3-none-any.whl) ;; *) echo "error: unexpected wheel name: $WHEEL" >&2; exit 1;; esac
# The one line in each file that names the wheel; anything else is an error, not a guess.
python3 - "$ROOT" "$WHEEL" <<'PY'
import re, sys
from pathlib import Path
root, wheel = Path(sys.argv[1]), sys.argv[2]
for name, pattern, line in (
        ("pyproject.toml", r'^    "\./vendor/voitta-browser/voitta_browser-[^"]+\.whl",$', f'    "./vendor/voitta-browser/{wheel}",'),
        ("requirements.txt", r'^\./vendor/voitta-browser/voitta_browser-\S+\.whl$', f"./vendor/voitta-browser/{wheel}")):
    p = root / name
    text, n = re.subn(pattern, line, p.read_text(), flags=re.M)
    if n != 1:
        sys.exit(f"error: {name} must have exactly one line naming the vendored wheel; found {n}")
    p.write_text(text)
    print(f"{name}: {wheel}")
PY
echo "vendored: $(ls "$DEST")"
