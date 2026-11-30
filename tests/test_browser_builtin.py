"""Voitta Browser built in (mcpproxy/browser.py): an MCP Servers entry of kind "voitta_browser".

The tools are Voitta Browser's own definitions; each Claude Code window is its own agent with a label people can tell
apart, or none is made; an agent closes when its sessions are gone; nothing is registered at start, and a Mac whose
Voitta Browser belongs to someone else is refused with the fix; the vendored release is exactly what this checkout
names, and the dev venv runs it.
"""
import asyncio
import gc
import hashlib
import json
import re
from importlib.metadata import version
from pathlib import Path

import pytest
from fastmcp import FastMCP

from mcpproxy import browser

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "voitta-browser"


# ---------------------------------------------------------------- the vendored release
def test_the_vendored_release_is_whole_and_named_everywhere_and_the_venv_runs_it():
    rel = json.loads((VENDOR / "latest.json").read_text())
    for part in ("connector", "extension"):
        f = VENDOR / rel[part]["file"]
        assert hashlib.sha256(f.read_bytes()).hexdigest() == rel[part]["sha256"], f"{f.name}: vendor it again"
    wheel = rel["connector"]["file"]
    assert f'"./vendor/voitta-browser/{wheel}",' in (ROOT / "pyproject.toml").read_text()
    assert f"./vendor/voitta-browser/{wheel}" in (ROOT / "requirements.txt").read_text()
    assert len(re.findall(r"voitta_browser-[^\"\s]+\.whl", (ROOT / "pyproject.toml").read_text())) == 1
    assert version("voitta-browser") == rel["version"], "the venv runs another Voitta Browser: pip install -r requirements.txt"
    assert "voitta-browser/connector/src" not in (ROOT / "pyproject.toml").read_text()      # no sibling checkout


# ---------------------------------------------------------------- the tools
def _defs(server):
    tools = asyncio.run(server.list_tools())
    return {t.name: t for t in tools}


class FakeApp:
    def __init__(self):
        self._mcp_tools, self._mcp_upstream_instructions = {}, {}


def test_the_entry_serves_voitta_browsers_own_tools_under_its_prefix():
    """Each tool is exactly Voitta Browser's function: its docstring as description, its parameters (and which are
    required) as the schema. voitta-browser's own tests pin those against what its MCP adapter lists."""
    import inspect
    from voitta_browser.link import Link
    from voitta_browser.tools import build_tools
    app = FakeApp()
    server = FastMCP("t")
    backend = browser.BuiltinBrowser({"kind": "voitta_browser", "prefix": "Val"}, app, browser.Agents(app=None))
    names = backend.mount(server)
    ours = _defs(server)
    assert sorted(ours) == sorted(names) and len(names) == 20 and all(n.startswith("Val_browser_") for n in names)
    assert app._mcp_tools["Val"] == sorted(names) and backend.peek_cached() == 20
    assert "You are driving a real Chrome browser" in app._mcp_upstream_instructions["Val"]
    for f in build_tools(Link(client={"label": "x"})):
        mine = ours[f"Val_{f.__name__}"]
        assert mine.description == inspect.cleandoc(f.__doc__), f.__name__
        params = inspect.signature(f).parameters
        assert sorted(mine.parameters.get("properties", {})) == sorted(params), f.__name__
        assert sorted(mine.parameters.get("required", [])) == sorted(
            n for n, p in params.items() if p.default is inspect.Parameter.empty), f.__name__


# ---------------------------------------------------------------- agents
def test_an_agent_is_labelled_by_its_project_or_its_client_and_otherwise_refused():
    assert browser.label_for("voitta-kvm", "claude-code", set()) == "Desktop · voitta-kvm"
    assert browser.label_for(None, "claude-code", set()) == "Desktop · claude-code"
    assert browser.label_for("a/b:c", None, set()) == "Desktop · abc"
    assert browser.label_for("x", None, {"Desktop · x"}) == "Desktop · x (2)"
    for project, client in ((None, None), ("", ""), ("::", None)):
        with pytest.raises(ValueError, match="told apart"):
            browser.label_for(project, client, set())


class FakeLink:
    def __init__(self, *a, **k):
        self.client, self.closed = k.get("client"), False

    async def close(self):
        self.closed = True


class Session:                                    # an MCP session object (weakly referenced by its agent)
    pass


def test_agents_per_window_and_closed_when_their_sessions_are_gone(monkeypatch):
    import voitta_browser.link, voitta_browser.tools
    monkeypatch.setattr(voitta_browser.link, "Link", FakeLink)
    monkeypatch.setattr(voitta_browser.tools, "build_tools", lambda link: [])
    monkeypatch.setattr(browser, "setup_problem", lambda app: None)

    async def go():
        agents = browser.Agents(app=Path("/Applications/Voitta Desktop.app"))
        s1, s2 = Session(), Session()
        a = await agents.get("1@x", "voitta-kvm", "claude-code", s1)
        assert a is await agents.get("1@x", "voitta-kvm", "claude-code", s2)        # one window, two sessions
        b = await agents.get("2@y", "voitta-kvm", "claude-code", Session())
        assert agents.labels() == ["Desktop · voitta-kvm", "Desktop · voitta-kvm (2)"]
        gc.collect()                                                                 # b's only session is gone
        await agents.sweep()
        assert agents.labels() == ["Desktop · voitta-kvm"] and b.link.closed and not a.link.closed
        del s1
        gc.collect()
        await agents.sweep()
        assert agents.labels() == ["Desktop · voitta-kvm"]                           # s2 still holds the window
        del s2
        gc.collect()
        await agents.sweep()
        assert agents.labels() == [] and a.link.closed
    asyncio.run(go())


def test_an_agent_closes_when_its_window_exits_though_a_session_still_holds_it(monkeypatch):
    import os
    import subprocess
    import voitta_browser.link, voitta_browser.tools
    monkeypatch.setattr(voitta_browser.link, "Link", FakeLink)
    monkeypatch.setattr(voitta_browser.tools, "build_tools", lambda link: [])
    monkeypatch.setattr(browser, "setup_problem", lambda app: None)
    gone = subprocess.Popen(["true"])
    gone.wait()

    async def go():
        agents = browser.Agents(app=Path("/x.app"))
        keep = Session()
        await agents.get(f"{gone.pid}@1", "p", "c", keep)
        await agents.get(f"{os.getpid()}@1", "q", "c", keep)
        await agents.get("some-session-id", None, "c", keep)
        await agents.sweep()
        assert agents.labels() == ["Desktop · c", "Desktop · q"]
    asyncio.run(go())


def test_no_agent_is_made_while_voitta_browser_is_not_set_up_for_this_app(monkeypatch):
    monkeypatch.setattr(browser, "setup_problem", lambda app: "not set up: Voitta Browser… → Install")

    async def go():
        agents = browser.Agents(app=Path("/Applications/Voitta Desktop.app"))
        with pytest.raises(browser.NotSetUp, match="Install"):
            await agents.get("1@x", "p", "claude-code", Session())
        assert agents.labels() == []
    asyncio.run(go())


def test_there_is_no_idle_timer():
    src = (ROOT / "mcpproxy" / "browser.py").read_text()
    assert "IDLE" not in src and "last_call" not in src


# ---------------------------------------------------------------- set-up: checked at start, done by Install
@pytest.fixture
def vb_home(tmp_path, monkeypatch):
    monkeypatch.setenv("VOITTA_BROWSER_HOME", str(tmp_path / "vb"))
    return tmp_path


def _app(tmp_path) -> Path:
    app = tmp_path / "Voitta Desktop.app"
    exe = app / "Contents" / "MacOS" / "Voitta Desktop"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return app


def test_setup_problems_name_what_is_wrong_and_the_fix(vb_home, monkeypatch):
    from voitta_browser import install as vb
    app = _app(vb_home)
    assert "runs from source" in browser.setup_problem(None)
    assert "not set up on this Mac" in browser.setup_problem(app)
    vb.install([browser.EXTENSION_ID], user_data_dir=str(vb_home / "chrome"))                 # the kvm route's install
    assert "installed by voitta-browser" in browser.setup_problem(app)
    with pytest.raises(vb.OwnerConflict):
        browser.install_native_host(app)                                                    # Install refuses too
    vb.uninstall()
    monkeypatch.setattr(vb, "target_dirs", lambda browsers, udd: [vb_home / "chrome" / "NativeMessagingHosts"])
    browser.install_native_host(app)
    assert browser.setup_problem(app) is None
    other = vb_home / "elsewhere"
    other.mkdir()
    assert "another copy of Voitta Desktop" in browser.setup_problem(_app(other))


def test_nothing_is_registered_at_start():
    src = (ROOT / "mcpproxy" / "server.py").read_text() + (ROOT / "mcpproxy" / "browser.py").read_text()
    calls = [m.start() for m in re.finditer(r"install_native_host\(", src)]
    assert len(calls) == 1                     # its definition only: the menu's Install is the one caller (step B)


def test_this_app_is_found_from_the_binary_and_none_from_source(tmp_path, monkeypatch):
    app = _app(tmp_path)
    monkeypatch.setattr(browser.sys, "argv", [str(app / "Contents" / "MacOS" / "Voitta Desktop")])
    assert browser.this_app() == app.resolve()
    monkeypatch.setattr(browser.sys, "argv", [str(ROOT / "app.py")])
    monkeypatch.setattr(browser.sys, "executable", str(ROOT / ".venv" / "bin" / "python"))
    assert browser.this_app() is None


# ---------------------------------------------------------------- an ordinary MCP Servers entry
def test_no_mode_switch_no_guessing_no_special_case():
    server = (ROOT / "mcpproxy" / "server.py").read_text()
    for gone in ("voitta_browser\") or {}", "_runs_voitta_browser", "browser_settings", "Voitta Browser (built-in)",
                 "builtin_browser"):
        assert gone not in server, gone
    settings = (ROOT / "ui" / "settings.js").read_text() + (ROOT / "ui" / "settings.html").read_text()
    assert "browser_mode" not in settings and "'voitta_browser'" in settings
    assert "voitta_browser" not in (ROOT / "config.py").read_text()
