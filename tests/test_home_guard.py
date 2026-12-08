"""The guard that keeps the test suite out of the developer's real home folder (tests/_home_guard.py)."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import _home_guard


def test_this_run_refuses_writes_into_the_real_home():
    probe = Path(_home_guard.real_home()) / f".voitta-home-guard-probe-{os.getpid()}"
    before = len(_home_guard.BLOCKED)
    try:
        with pytest.raises(PermissionError):
            probe.write_text("x")
    finally:
        if probe.exists():                    # only if the guard failed
            probe.unlink()
        del _home_guard.BLOCKED[before:]      # an expected refusal must not fail the run
    assert not probe.exists()


def test_the_checkout_and_temp_folders_stay_writable(tmp_path):
    (tmp_path / "ok.txt").write_text("ok")
    assert (tmp_path / "ok.txt").read_text() == "ok"


_SCRIPT = textwrap.dedent("""
    import importlib.util, json, os, shutil, sqlite3, sys
    spec = importlib.util.spec_from_file_location("g", sys.argv[1])
    g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
    home, allowed = sys.argv[2], sys.argv[3]
    g.install([home], [allowed])
    cfg = os.path.join(home, "apps.json")
    attempts = {
        "open for writing": lambda: open(cfg, "w"),
        "append": lambda: open(cfg, "a"),
        "os.open create": lambda: os.open(os.path.join(home, "n"), os.O_CREAT | os.O_WRONLY),
        "replace into": lambda: os.replace(os.path.join(allowed, "f"), cfg),
        "delete": lambda: os.remove(cfg),
        "mkdir": lambda: os.mkdir(os.path.join(home, "d")),
        "rmtree": lambda: shutil.rmtree(os.path.join(home, "sub")),
        "copy into": lambda: shutil.copyfile(os.path.join(allowed, "f"), cfg),
        "sqlite": lambda: sqlite3.connect(os.path.join(home, "x.db")),
    }
    refused = {}
    for name, fn in attempts.items():
        try:
            fn(); refused[name] = False
        except PermissionError:
            refused[name] = True
    reads = open(cfg).read()
    open(os.path.join(allowed, "g"), "w").write("fine")
    print(json.dumps({"refused": refused, "read": reads, "blocked": len(g.BLOCKED)}))
""")


def test_every_kind_of_write_is_refused_and_reads_are_not(tmp_path):
    """Run in a separate process against a stand-in home, so nothing real is at risk."""
    import json
    home, allowed = tmp_path / "home", tmp_path / "allowed"
    (home / "sub").mkdir(parents=True)
    allowed.mkdir()
    (home / "apps.json").write_text("REAL")
    (allowed / "f").write_text("f")
    out = subprocess.run([sys.executable, "-c", _SCRIPT, _home_guard.__file__, str(home), str(allowed)],
                         capture_output=True, text=True, check=True, env={**os.environ, "PYTHONPATH": ""})
    result = json.loads(out.stdout)
    assert all(result["refused"].values()), result["refused"]
    assert result["read"] == "REAL" and (home / "apps.json").read_text() == "REAL"
    assert (home / "sub").exists() and not (home / "x.db").exists()
    assert result["blocked"] == len(result["refused"])


def test_python_child_processes_get_the_guard_too():
    probe = Path(_home_guard.real_home()) / f".voitta-home-guard-child-{os.getpid()}"
    try:
        out = subprocess.run([sys.executable, "-c", f"open({str(probe)!r}, 'w')"], capture_output=True, text=True)
        assert out.returncode != 0 and "PermissionError" in out.stderr
    finally:
        if probe.exists():
            probe.unlink()
    assert not probe.exists()
