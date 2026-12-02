"""The one startup every front end shares (app_base.py) and what it guarantees, on every platform.

    a busy proxy port   → StartupError, exit 2, nothing of a running copy touched; never another port
    a proxy that fails  → StartupError from start_background_servers; whatever started is stopped
    a local MCP server  → launched with a pid record; an orphan of ours is stopped, anyone else's port is left alone
    a sign-in server    → not mounted outside the menu bar app, and says so
    --configure-claude  → writes Claude Code's config for this app's ports, exit 0 / 1
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import app_base
import mcp_lifecycle
from app_base import AppBase, StartupError
from mcpproxy.server import needs_sign_in

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listen(port: int) -> socket.socket:
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen()
    return s


def _write_config(home: Path, llm: int, mcp: int, **extra) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "apps.json").write_text(json.dumps({"llm_proxy": {"port": llm}, "mcp_proxy": {"port": mcp},
                                                "mcp_servers": [], **extra}))


class _App(AppBase):
    terminal_mode = True


@pytest.fixture
def home(tmp_home, monkeypatch):
    monkeypatch.setattr(app_base, "CONFIG_PATH", tmp_home / "apps.json")
    import config
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_home / "apps.json")
    return tmp_home


# ── ports ─────────────────────────────────────────────────────────────────────

def test_a_busy_proxy_port_is_a_startup_failure_naming_port_and_setting(home):
    llm, mcp = _free_port(), _free_port()
    _write_config(home, llm, mcp)
    with _listen(mcp):
        with pytest.raises(StartupError) as e:
            _App()._init_base()
    assert f"MCP proxy port {mcp} is already in use" in str(e.value) and "mcp_proxy.port" in str(e.value)


def test_the_same_port_for_both_proxies_is_refused(home):
    port = _free_port()
    _write_config(home, port, port)
    with pytest.raises(StartupError, match="must differ"):
        _App()._init_base()


def test_no_code_path_picks_another_port():
    """The old fallback (an OS-assigned port when the configured one was busy) is gone for good."""
    for path in ("app_base.py", "ui/menu.py", "ui/_native.py", "ui/tui/app.py", "headless.py", "mcp_lifecycle.py"):
        text = (ROOT / path).read_text()
        for gone in ("_grab_free_port", "_resolve_port", "Use another port", 'bind(("127.0.0.1", 0))'):
            assert gone not in text, f"{path} still has {gone!r}"


def test_a_proxy_that_cannot_bind_fails_the_startup(home, monkeypatch):
    """The port was free at the check, then taken before the bind: start_background_servers raises, never limps."""
    llm, mcp = _free_port(), _free_port()
    _write_config(home, llm, mcp)
    app = _App()
    app._init_base()
    app._build_proxy_stack()
    monkeypatch.setattr(app_base, "STARTUP_TIMEOUT_S", 15.0)
    import runtime as runtime_mod
    rt = runtime_mod.AsyncRuntime()
    monkeypatch.setattr(runtime_mod, "runtime", rt)
    with _listen(llm):
        with pytest.raises(StartupError, match=f"LLM proxy port {llm} is already in use"):
            app.start_background_servers()
    assert not rt.running                              # the half-started runtime was stopped, not left behind


# ── the whole app, as a person runs it ────────────────────────────────────────

def _run_app(home: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    env = {**os.environ, "VOITTA_DESKTOP_HOME": str(home)}
    return subprocess.run([sys.executable, "app.py", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=timeout)


def test_busy_port_exits_2_and_leaves_a_running_copys_state_alone(tmp_path):
    home = tmp_path / "home"
    llm, mcp = _free_port(), _free_port()
    _write_config(home, llm, mcp)
    marker = home / "state" / "last_run.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"pid": 1, "status": "running"}')        # what a running copy left
    with _listen(llm):
        r = _run_app(home, "--headless")
    assert r.returncode == app_base.EXIT_STARTUP_FAILED, r.stderr[-2000:]
    assert f"LLM proxy port {llm} is already in use" in r.stderr
    assert json.loads(marker.read_text()) == {"pid": 1, "status": "running"}


def test_headless_serves_both_proxies_and_stops_cleanly_on_sigterm(tmp_path):
    import urllib.request
    home = tmp_path / "home"
    llm, mcp = _free_port(), _free_port()
    _write_config(home, llm, mcp)
    env = {**os.environ, "VOITTA_DESKTOP_HOME": str(home)}
    proc = subprocess.Popen([sys.executable, "app.py", "--headless"], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        line = ""
        deadline = time.monotonic() + 60
        while "running headless" not in line and time.monotonic() < deadline:
            line = proc.stdout.readline()
            assert line or proc.poll() is None, "headless exited before it started"
        assert "running headless" in line
        assert urllib.request.urlopen(f"http://127.0.0.1:{llm}/_voitta/llm/", timeout=10).status == 200
        req = urllib.request.Request(
            f"http://127.0.0.1:{mcp}/mcp", method="POST",
            headers={"content-type": "application/json", "accept": "application/json, text/event-stream"},
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).encode())
        assert urllib.request.urlopen(req, timeout=10).status == 200
    finally:
        proc.terminate()
        code = proc.wait(timeout=30)
    assert code == 0
    marker = json.loads((home / "state" / "last_run.json").read_text())
    assert marker["status"] == "clean"


# ── local MCP servers: our orphans are stopped, nobody else's ─────────────────

def _sleeper(tag: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(120)  # {tag}"])


def test_an_orphan_of_ours_is_stopped_by_its_pid_record(tmp_home):
    # Longer than 80 columns on every machine: ps cuts at 80 unless told not to (-ww), and a cut line never matched
    # its record (it passed locally and failed on CI's deep venv path).
    tag = "ours " + "x" * 100
    proc = _sleeper(tag)
    argv = [sys.executable, "-c", f"import time; time.sleep(120)  # {tag}"]
    mcp_lifecycle._write_pid_record("jira", proc.pid, argv)
    mcp_lifecycle._stop_recorded_orphan("jira", "Jira")
    assert proc.wait(timeout=10) is not None
    assert not mcp_lifecycle._pid_record("jira").exists()


def test_a_reused_pid_is_not_ours_and_is_left_running(tmp_home):
    stranger = _sleeper("someone else")
    try:
        mcp_lifecycle._write_pid_record("jira", stranger.pid, ["uvx", "mcp-atlassian"])
        mcp_lifecycle._stop_recorded_orphan("jira", "Jira")
        time.sleep(0.3)
        assert stranger.poll() is None
        assert not mcp_lifecycle._pid_record("jira").exists()
    finally:
        stranger.kill()
        stranger.wait()


def test_a_server_whose_port_someone_else_holds_is_reported_not_started(tmp_home, monkeypatch):
    port = _free_port()
    checkout = tmp_home / "server"
    checkout.mkdir(parents=True)
    server = {"name": "Local", "prefix": "local", "kind": "subprocess",
              "subprocess": {"template": "http_command", "cwd": str(checkout), "port": port,
                             "command": [sys.executable, "-c", "pass"]}}
    app = _App()
    app._config = {"mcp_servers": [server]}
    monkeypatch.setattr(app, "_wait_port_free", lambda p, timeout_s=3.0: mcp_lifecycle.port_is_free(p))
    with _listen(port):
        app._start_mcp_subprocesses()
    status = app.mcp_server_status("local")
    assert status["state"] == "failed" and f"port {port} is in use" in status["error"]
    assert "local" not in app._subprocesses


def test_a_launched_server_is_recorded_and_unrecorded_when_stopped(tmp_home):
    checkout = tmp_home / "server"
    checkout.mkdir(parents=True)
    server = {"name": "Local", "prefix": "local", "kind": "subprocess",
              "subprocess": {"template": "http_command", "cwd": str(checkout), "port": _free_port(),
                             "command": [sys.executable, "-c", "import time; time.sleep(60)"]}}
    app = _App()
    app._config = {"mcp_servers": [server]}
    app._start_mcp_subprocesses()
    try:
        record = json.loads(mcp_lifecycle._pid_record("local").read_text())
        assert record["pid"] == app._subprocesses["local"]["proc"].pid
        assert app.mcp_server_status("local")["state"] == "running"
    finally:
        app._stop_mcp_subprocesses()
    assert not mcp_lifecycle._pid_record("local").exists()


# ── servers that need a sign-in ──────────────────────────────────────────────

def test_sign_in_servers_are_recognised():
    assert needs_sign_in({"auth": {"type": "oauth_app"}})
    assert needs_sign_in({"auth": {"type": "voitta_rag_legacy"}})
    assert not needs_sign_in({"auth": {"type": "bearer"}})
    assert not needs_sign_in({"kind": "subprocess"})


# ── --configure-claude ────────────────────────────────────────────────────────

def _digest(path: Path) -> str | None:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def test_configure_claude_writes_claude_codes_config_for_this_apps_ports(tmp_path):
    """The real command, in a scratch Claude config. With the `claude` CLI installed all three steps run (the MCP
    entry and the mod through it); without it the LLM step still runs, and the other two say what is missing."""
    from llmgw.web import LlmAccounts
    home = tmp_path / "home"
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    llm, mcp = _free_port(), _free_port()
    _write_config(home, llm, mcp)
    real = [Path.home() / ".claude.json", Path.home() / ".claude" / "settings.json"]
    before = [_digest(p) for p in real]
    env = {**os.environ, "VOITTA_DESKTOP_HOME": str(home), "CLAUDE_CONFIG_DIR": str(claude_dir)}
    r = subprocess.run([sys.executable, "app.py", "--configure-claude"], cwd=ROOT, env=env, capture_output=True,
                       text=True, timeout=180)
    assert "ok    LLM proxy" in r.stdout, r.stdout + r.stderr[-1500:]
    settings = json.loads((claude_dir / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == f"http://127.0.0.1:{llm}"
    assert json.loads((home / "apps.json").read_text())["claude_link"]["armed"] is True
    if LlmAccounts._claude_bin():
        assert r.returncode == 0, r.stdout
        entry = json.loads((claude_dir / ".claude.json").read_text())["mcpServers"]["voitta"]
        assert entry["url"] == f"http://127.0.0.1:{mcp}/mcp"
    else:
        assert r.returncode == 1 and "FAIL  MCP entry: Claude Code (the `claude` command) is not installed" in r.stdout
    assert [_digest(p) for p in real] == before                       # the developer's own config is untouched
