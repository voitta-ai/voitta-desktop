#!/usr/bin/env bash
# Build the Voitta Desktop .app via briefcase.
#
# Lives at scripts/ but cd's to repo root because briefcase reads
# pyproject.toml from CWD and writes build/ + dist/ next to it.
#
#   ./scripts/build_app.sh                 # standalone build (~2-4 min)
#   ./scripts/build_app.sh --clean         # nuke build/ dist/ wheels/ first
#   ./scripts/build_app.sh --package       # also produce a .dmg in dist/ (ad-hoc)
#
# A local build bumps the version's last number first (0.2.0b6 → 0.2.0b7),
# so no two builds share a version. --bump is accepted but no longer needed.
# --no-bump builds exactly the version in pyproject.toml; release.yml uses it
# so that the app and DMG carry the same version as the release tag.
#
# Code-sign + notarise (one-command frictionless distribution):
#
#   ./scripts/build_app.sh --package \
#       --sign "Developer ID Application: roman semeine (KU3WTX9RXB)" \
#       --notarize
#
# Output:
#   build/voitta_desktop/macos/app/Voitta Desktop.app   # the bundle
#   dist/Voitta Desktop-0.1.0.dmg                       # only with --package
#
# Distribution friction by mode:
#
#   --package                 — ad-hoc signed. Recipient sees Gatekeeper
#                               warning, must right-click → Open the
#                               first time. Free.
#   --package --sign …        — Developer ID signed. Removes "unidentified
#                               developer" wording, but on macOS 10.15+
#                               Gatekeeper still wants notarisation.
#   --package --sign … --notarize
#                             — fully Gatekeeper-clean. Recipient
#                               double-clicks, no warning, no friction.
#
# Notarisation prerequisite (one-time, already done on this machine for
# voitta-bookmarklet — same keychain profile is reused):
#
#   xcrun notarytool store-credentials voitta-notary \
#     --apple-id you@example.com --team-id KU3WTX9RXB
#   # (paste the app-specific password from
#   #  https://appleid.apple.com → Sign-In and Security)
#
#   The keychain profile name "voitta-notary" is what --notarize looks
#   up; override via $VOITTA_NOTARY_PROFILE env var.

set -euo pipefail

# Resolve repo root from this script's location.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

VENV="$ROOT/.venv"

CLEAN=0
BUMP=1
PACKAGE=0
SIGN_IDENTITY=""
NOTARIZE=0
NOTARY_PROFILE="${VOITTA_NOTARY_PROFILE:-voitta-notary}"

# Manual arg loop because --sign takes a value containing spaces and
# parens, e.g. "Developer ID Application: roman semeine (KU3WTX9RXB)".
while [ $# -gt 0 ]; do
  case "$1" in
    --clean)    CLEAN=1; shift ;;
    --bump)     shift ;;  # the default; still accepted
    --no-bump)  BUMP=0;  shift ;;
    --package)  PACKAGE=1; shift ;;
    --sign)
      if [ $# -lt 2 ] || [ -z "$2" ]; then
        echo "[build_app] --sign needs an identity string" >&2
        exit 2
      fi
      SIGN_IDENTITY="$2"; shift 2 ;;
    --notarize) NOTARIZE=1; shift ;;
    -h|--help)
      sed -n '2,55p' "$0"; exit 0 ;;
    *)
      echo "[build_app] unknown arg: $1" >&2
      exit 2 ;;
  esac
done

# ---------------------------------------------------------------------------
# Version bump + stamp
#
# Every local build gets its own version, with or without --package: two
# builds never share one, so the version in Settings always tells them apart.
# The trailing number goes up (0.2.0b3 → 0.2.0b4, 0.2.1 → 0.2.2), skipping
# any version already tagged (here or on origin). If the build fails, the
# old version is put back, so a retry doesn't burn a number. On success the
# bump is left in pyproject.toml (and _version.py) for the next commit;
# release.yml publishes that version when it reaches master, building it with
# --no-bump: the committed version is already the one being released.
# ---------------------------------------------------------------------------
read_version() {
  "$VENV/bin/python" - <<'PYEOF'
import tomllib
with open("pyproject.toml", "rb") as f:
    d = tomllib.load(f)
print(d["tool"]["briefcase"]["version"])
PYEOF
}

next_version() {
  "$VENV/bin/python" - "$1" <<'PYEOF'
import re, sys
m = re.fullmatch(r"(.*?)(\d+)", sys.argv[1])
if not m:
    sys.exit(f"[build_app] can't bump {sys.argv[1]!r}: it doesn't end in a number")
print(f"{m.group(1)}{int(m.group(2)) + 1}")
PYEOF
}

BUMPED_FROM=""
restore_version() {
  local status=$?
  if [ "$status" -ne 0 ] && [ -n "$BUMPED_FROM" ]; then
    sed -i '' "s/^version = \"$(read_version)\"/version = \"$BUMPED_FROM\"/" "$ROOT/pyproject.toml"
    echo "__version__ = \"$BUMPED_FROM\"" > "$ROOT/src/voitta_desktop/_version.py"
    echo "[build_app] build failed: version put back to $BUMPED_FROM" >&2
  fi
  return "$status"
}
trap restore_version EXIT

if [ "$BUMP" -eq 1 ]; then
  # Versions CI already released are tagged on origin; best effort when offline.
  git fetch -q --tags origin 2>/dev/null || true
  CURRENT_VER=$(read_version)
  NEW_VER=$(next_version "$CURRENT_VER")
  while [ -n "$(git tag -l "v$NEW_VER")" ]; do
    NEW_VER=$(next_version "$NEW_VER")
  done
  sed -i '' "s/^version = \"$CURRENT_VER\"/version = \"$NEW_VER\"/" pyproject.toml
  BUMPED_FROM="$CURRENT_VER"
  echo "[build_app] version bump: $CURRENT_VER → $NEW_VER"
fi

VERSION=$("$VENV/bin/python" - <<'PYEOF'
import tomllib
with open("pyproject.toml", "rb") as f:
    d = tomllib.load(f)
print(d["tool"]["briefcase"]["version"])
PYEOF
)
echo "[build_app] building version $VERSION"

# Stamp version into the package so the frozen .app can read it at runtime.
echo "__version__ = \"$VERSION\"" > "$ROOT/src/voitta_desktop/_version.py"

if [ "$NOTARIZE" -eq 1 ] && [ -z "$SIGN_IDENTITY" ]; then
  echo "[build_app] --notarize requires --sign \"<Developer ID identity>\" — Apple won't notarise an ad-hoc bundle." >&2
  exit 2
fi
if [ -n "$SIGN_IDENTITY" ] && [ "$PACKAGE" -eq 0 ]; then
  echo "[build_app] --sign without --package has no effect (briefcase only signs at package time). Add --package." >&2
  exit 2
fi

if [ ! -d "$VENV" ]; then
  echo "[build_app] no .venv found — run:  python -m venv .venv && .venv/bin/pip install -r requirements.txt briefcase" >&2
  exit 1
fi

# Make sure briefcase is installed in the venv. We don't add briefcase to
# requirements.txt because terminal dev doesn't need it — only this script.
echo "[build_app] ensuring briefcase is installed..."
"$VENV/bin/pip" install -q briefcase

if [ "$CLEAN" -eq 1 ]; then
  echo "[build_app] cleaning build/, dist/, wheels/..."
  rm -rf "$ROOT/build" "$ROOT/dist" "$ROOT/wheels"
fi

# Generate the .app icon if it isn't already there.
if [ ! -f "$ROOT/images/AppIcon.icns" ]; then
  echo "[build_app] generating images/AppIcon.icns..."
  "$ROOT/scripts/make_icns.sh"
fi

# rumps is sdist-only on PyPI; briefcase passes --only-binary :all: to pip
# so we pre-build a wheel locally and reference it via relative path in
# pyproject.toml's `requires` list.
mkdir -p "$ROOT/wheels"
if ! ls "$ROOT/wheels"/rumps-*.whl >/dev/null 2>&1; then
  echo "[build_app] pre-building rumps wheel..."
  "$VENV/bin/pip" wheel --no-deps --quiet -w "$ROOT/wheels" rumps
fi

# briefcase create — downloads CPython support package, installs deps into
# the bundle's standalone Python. Idempotent if no spec changes.
APP_DIR="$ROOT/build/voitta_desktop/macos/app/Voitta Desktop.app"
# A bundle left half-made (an interrupted build, or a packaging step that
# moved it) still has its folder but lacks the app code or the Python it
# runs; `briefcase update` then dies on the missing Contents/Resources/app.
# Treat that like no bundle: start build/ for this app over and create it.
# With the bundle gone but briefcase's template left (briefcase.toml beside
# it), `briefcase create` refuses to overwrite the template: same remedy.
if [ "$CLEAN" -eq 0 ] && [ -d "$ROOT/build/voitta_desktop/macos/app" ] && \
   { [ ! -d "$APP_DIR/Contents/Resources/app" ] || [ ! -d "$APP_DIR/Contents/Frameworks/Python.framework" ]; }; then
  echo "[build_app] $APP_DIR is incomplete; recreating it..."
  rm -rf "$ROOT/build/voitta_desktop/macos/app"
fi
if [ ! -d "$APP_DIR" ] || [ "$CLEAN" -eq 1 ]; then
  echo "[build_app] briefcase create..."
  "$VENV/bin/briefcase" create macOS app --no-input
fi

# Voitta Browser: the vendored release must be exactly what latest.json says
# (scripts/vendor_voitta_browser.sh), and the bundle must hold that wheel.
# `update` alone never reinstalls requirements, so a newly vendored wheel
# would otherwise not reach the bundle.
VB="$ROOT/vendor/voitta-browser"
VB_WHEEL="$("$VENV/bin/python" - "$VB" <<'PY'
import hashlib, json, sys
from pathlib import Path
d = Path(sys.argv[1])
rel = json.loads((d / "latest.json").read_text())
for part in ("connector", "extension"):
    f = d / rel[part]["file"]
    if hashlib.sha256(f.read_bytes()).hexdigest() != rel[part]["sha256"]:
        sys.exit(f"[build_app] {f.name} does not match vendor/voitta-browser/latest.json: vendor it again")
print(rel["connector"]["file"])
PY
)"
grep -qF "./vendor/voitta-browser/$VB_WHEEL" "$ROOT/pyproject.toml" \
  || { echo "[build_app] pyproject.toml does not name the vendored $VB_WHEEL: run scripts/vendor_voitta_browser.sh" >&2; exit 1; }
VB_VERSION="$(echo "$VB_WHEEL" | sed -E 's/^voitta_browser-(.+)-py3-none-any\.whl$/\1/')"
UPDATE_REQS=""
if ! ls -d "$APP_DIR/Contents/Resources/app_packages/voitta_browser-$VB_VERSION.dist-info" >/dev/null 2>&1; then
  echo "[build_app] Voitta Browser $VB_VERSION is not in the bundle: reinstalling requirements..."
  UPDATE_REQS="--update-requirements"
fi

# briefcase update — re-stages source + resources without re-installing
# wheels (unless the Voitta Browser wheel changed, above).
echo "[build_app] briefcase update (sync source + resources)..."
"$VENV/bin/briefcase" update macOS app --no-input $UPDATE_REQS

# `update` refreshes the code but NOT Info.plist — only `create` writes that.
# So every build after the first ships a bundle whose Finder-visible version
# is whatever `create` last saw, while the code inside is current. Stamp it
# here, BEFORE `build` signs the bundle: editing the plist afterwards would
# invalidate the seal we are about to apply.
PLIST="$APP_DIR/Contents/Info.plist"
if [ -f "$PLIST" ]; then
  for key in CFBundleShortVersionString CFBundleVersion; do
    /usr/libexec/PlistBuddy -c "Set :$key $VERSION" "$PLIST" 2>/dev/null \
      || /usr/libexec/PlistBuddy -c "Add :$key string $VERSION" "$PLIST"
  done
  echo "[build_app] Info.plist stamped: $(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$PLIST")"
fi

# briefcase build — strips, signs (ad-hoc by default).
echo "[build_app] briefcase build (ad-hoc sign)..."
"$VENV/bin/briefcase" build macOS app --no-input

if [ ! -d "$APP_DIR" ]; then
  echo "[build_app] briefcase reported success but $APP_DIR is missing." >&2
  exit 1
fi

# Prove the bundle can import itself before we spend minutes signing and
# notarising it. `sources` enumerates root modules by hand with no glob, so
# a new one that isn't listed is missing from the bundle — and neither the
# tests nor `python app.py` notice, because both run from the repo where the
# file exists. Shipped twice already; now it fails the build instead.
echo "[build_app] verifying the bundle imports itself..."
"$VENV/bin/python" "$ROOT/scripts/check_bundle.py" "$APP_DIR"

if [ "$PACKAGE" -eq 1 ]; then
  # Wipe dist/ entirely so artefacts don't accumulate — only the current
  # build's output should be present. briefcase recreates dist/ on package.
  if [ -d "$ROOT/dist" ]; then
    echo "[build_app] wiping dist/ ..."
    rm -rf "$ROOT/dist"
  fi
  mkdir -p "$ROOT/dist"

  if [ -z "$SIGN_IDENTITY" ]; then
    echo "[build_app] briefcase package (DMG, ad-hoc sign)..."
    "$VENV/bin/briefcase" package macOS app --adhoc-sign --no-input
  else
    echo "[build_app] briefcase package — signing as: $SIGN_IDENTITY"
    "$VENV/bin/briefcase" package macOS app \
      --identity "$SIGN_IDENTITY" \
      --no-input

    if [ "$NOTARIZE" -eq 1 ]; then
      DMG=$(ls -1 "$ROOT/dist/"*.dmg 2>/dev/null | head -1)
      if [ -z "$DMG" ]; then
        echo "[build_app] expected a .dmg under dist/ but none found." >&2
        exit 1
      fi
      echo "[build_app] notarising $DMG (profile: $NOTARY_PROFILE)..."
      if ! xcrun notarytool submit "$DMG" \
           --keychain-profile "$NOTARY_PROFILE" \
           --wait; then
        echo "[build_app] notarytool reported failure." >&2
        echo "[build_app]   (run: xcrun notarytool log <submission-id> --keychain-profile $NOTARY_PROFILE)" >&2
        exit 1
      fi
      echo "[build_app] stapling notarisation ticket..."
      xcrun stapler staple "$DMG"
      echo "[build_app] verifying with spctl..."
      spctl -a -vv --type install "$DMG" || true
    fi
  fi

  # Guard against silent empty DMGs: briefcase ignores a failed `ditto`
  # (e.g. com.apple.provenance EPERM when the build host lacks Full Disk
  # Access) and ships a notarised-but-empty image. Mount and confirm the
  # .app is actually inside.
  DMG=$(ls -1 "$ROOT/dist/"*.dmg 2>/dev/null | head -1)
  if [ -n "$DMG" ]; then
    MP=$(mktemp -d)
    if hdiutil attach "$DMG" -mountpoint "$MP" -nobrowse -quiet; then
      if ls -d "$MP/"*.app >/dev/null 2>&1; then
        echo "[build_app] verified: .app present inside $DMG"
        hdiutil detach "$MP" -quiet || true
      else
        echo "[build_app] ERROR: $DMG contains no .app — packaging dropped the bundle." >&2
        echo "[build_app]   Likely cause: build host lacks Full Disk Access (ditto EPERM on com.apple.provenance)." >&2
        hdiutil detach "$MP" -quiet || true
        rmdir "$MP" 2>/dev/null || true
        exit 1
      fi
    fi
    rmdir "$MP" 2>/dev/null || true
  fi

  # A Developer-ID DMG that isn't notarised is rejected by Gatekeeper, so it
  # is not a shippable artefact. This has to be asserted rather than assumed:
  # briefcase runs its own notarisation when given a real --identity, and it
  # exits 0 even when that upload fails ("Submitting app for notarization...
  # errored"), so `set -e` never fires and the build claims success while
  # dist/ holds an unnotarised image.
  if [ -n "$SIGN_IDENTITY" ] && [ -n "$DMG" ]; then
    echo "[build_app] verifying notarisation..."
    if ! xcrun stapler validate "$DMG" >/dev/null 2>&1; then
      echo "[build_app] ERROR: $DMG is signed but has no notarisation ticket." >&2
      echo "[build_app]   Gatekeeper will reject it on any other machine." >&2
      echo "[build_app]   RESUBMIT — do not wait on an existing submission." >&2
      echo "[build_app]   An aborted upload (\"abortedUpload ... Connection reset by peer\")" >&2
      echo "[build_app]   still registers a submission id, but Apple never receives the" >&2
      echo "[build_app]   complete artefact, so that id sits at 'In Progress' indefinitely" >&2
      echo "[build_app]   — observed at 10+ hours. Only a clean upload reaches 'Accepted'." >&2
      echo "[build_app]     xcrun notarytool submit \"$DMG\" --keychain-profile $NOTARY_PROFILE --wait" >&2
      echo "[build_app]     xcrun stapler staple \"$DMG\"" >&2
      exit 1
    fi
    if ! spctl -a -t open --context context:primary-signature "$DMG" >/dev/null 2>&1; then
      echo "[build_app] ERROR: $DMG failed Gatekeeper assessment." >&2
      spctl -a -t open --context context:primary-signature -vv "$DMG" >&2 || true
      exit 1
    fi
    echo "[build_app] verified: notarised, stapled, Gatekeeper-accepted"
  fi
fi

echo
echo "[build_app] done."
echo "    $APP_DIR"
du -sh "$APP_DIR" 2>/dev/null | sed 's/^/    size  /'
if [ "$PACKAGE" -eq 1 ]; then
  ls -1 dist/*.dmg 2>/dev/null | sed 's/^/    dmg   /'
fi
echo
echo "    open \"$APP_DIR\""
echo "    .venv/bin/briefcase run macOS app   # alt: streams stdout/stderr"
