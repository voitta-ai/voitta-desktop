"""Redirect every on-disk path into a throwaway tree.

``paths.ROOT`` is resolved at import time, so this has to run before any
application module is imported — which conftest does. Without it the tests
would read and write the developer's real config, logs and object store;
``vt_object_store.clear()`` alone would wipe a live store.
"""

import os
import sys
import tempfile
from pathlib import Path

# First of all: refuse any write into the real home folder (outside this
# checkout), whatever was imported before this file ran. See _home_guard.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _home_guard  # noqa: E402

_REPO = str(Path(__file__).resolve().parent.parent)
_GUARD = {"protected": [_home_guard.real_home()], "allowed": [_REPO]}
_home_guard.install(**_GUARD)

# App code imported before this point (a `-p` plugin, say) has already bound
# its paths to the real home, and may hold open files there. Don't run at all.
_early = _home_guard.app_modules_loaded(_REPO)
if _early:
    raise SystemExit(
        "refusing to run: application modules were imported before tests/conftest.py "
        f"redirected the home folder ({', '.join(sorted(_early)[:5])}). They would use the "
        "real ~/.voitta-desktop. Don't pass -p plugins that import the app.")

_TMP_HOME = Path(tempfile.mkdtemp(prefix="voitta-desktop-tests-"))
os.environ["VOITTA_DESKTOP_HOME"] = str(_TMP_HOME)
# Claude Code's own config too (~/.claude.json, read by llmgw/window_header and
# by any real `claude` the code under test might start). On 2026-10-24 a test
# that faked `claude plugin` but not `claude mcp` re-pointed the developer's
# real "voitta" MCP entry at a temp file. With this, a real `claude` run here
# only ever sees a throwaway config.
_TMP_CLAUDE = _TMP_HOME / "claude-config"
_TMP_CLAUDE.mkdir()
os.environ["CLAUDE_CONFIG_DIR"] = str(_TMP_CLAUDE)
# Python child processes started by tests get the same guard.
os.environ.update(_home_guard.child_env(str(_TMP_HOME / "_home_guard"), **_GUARD))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

import paths  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    """Fail the run if any write into the real home folder was refused, even one a test swallowed."""
    if _home_guard.BLOCKED:
        lines = "\n".join(f"  {event}: {path}" for event, path in _home_guard.BLOCKED)
        sys.stderr.write(f"\nREFUSED {len(_home_guard.BLOCKED)} write(s) into the real home folder:\n{lines}\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_collection_modifyitems(config, items):
    """Tests marked ``macos`` drive real AppKit objects; elsewhere they are skipped, with the reason shown."""
    if sys.platform == "darwin":
        return
    skip = pytest.mark.skip(reason="needs the macOS AppKit bridge")
    for item in items:
        if item.get_closest_marker("macos"):
            item.add_marker(skip)


@pytest.fixture
def tmp_home(tmp_path, monkeypatch):
    """Point the path module at a per-test tree.

    Rebinds the module attributes rather than re-importing, since callers
    captured them at their own import time.
    """
    root = tmp_path / "home"
    monkeypatch.setattr(paths, "ROOT", root)
    monkeypatch.setattr(paths, "CONFIG_PATH", root / "apps.json")
    monkeypatch.setattr(paths, "LOG_DIR", root / "logs")
    monkeypatch.setattr(paths, "STATE_DIR", root / "state")
    monkeypatch.setattr(paths, "CACHE_DIR", root / "cache")
    monkeypatch.setattr(paths, "TOOL_CACHE_DIR", root / "cache" / "tools")
    monkeypatch.setattr(paths, "OBJECT_STORE_PATH", root / "state" / "objects.db")
    monkeypatch.setattr(paths, "RUN_MARKER_PATH", root / "state" / "last_run.json")
    monkeypatch.setattr(
        paths, "_ALL_DIRS",
        (root, root / "logs", root / "state", root / "cache", root / "cache" / "tools"),
    )
    return root
