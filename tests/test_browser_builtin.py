"""Voitta Browser built in (mcpproxy/browser.py): the tools register with Voitta Browser's own definitions, each
Claude Code window gets its own agent and label, and an external voitta-browser entry is not mounted twice."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

BROWSER_SRC = Path(__file__).resolve().parents[2] / "voitta-browser" / "connector" / "src"
if BROWSER_SRC.is_dir():
    sys.path.insert(0, str(BROWSER_SRC))
pytest.importorskip("voitta_browser.tools")

from fastmcp import FastMCP  # noqa: E402

from mcpproxy import browser  # noqa: E402
from mcpproxy.server import _runs_voitta_browser  # noqa: E402

BASELINE = BROWSER_SRC.parent / "tests" / "fixtures" / "tools-baseline.json"


def norm(schema: dict) -> str:
    s = json.loads(json.dumps(schema))
    s.pop("title", None)
    s.pop("additionalProperties", None)        # fastmcp adds it: unknown arguments are refused, nothing else changes
    for p in s.get("properties", {}).values():
        p.pop("title", None)
    s["required"] = sorted(s.get("required", []))
    return json.dumps(s, sort_keys=True)


def test_the_tools_are_voitta_browsers_own_definitions():
    srv = FastMCP("t")
    names = browser.mount(srv, browser.Agents())
    tools = {t.name: t for t in asyncio.run(srv.list_tools())}
    assert len(names) == 20 and set(names) == set(tools)
    if BASELINE.exists():
        base = {t["name"]: t for t in json.loads(BASELINE.read_text())["tools"]}
        for name, t in tools.items():
            b = base[name.removeprefix("web_")]
            assert t.description == b["description"], name
            assert norm(t.parameters) == norm(b["input_schema"]), name


def test_each_window_is_its_own_agent_with_a_label_people_can_tell_apart(monkeypatch):
    monkeypatch.setattr(browser, "_project_of", lambda w: {"1@a": "voitta-kvm", "2@b": "voitta-kvm", "3@c": "FUSION"}.get(w))
    agents = browser.Agents()

    async def run():
        a = await agents.get("1@a", "1@a", "s1")
        b = await agents.get("2@b", "2@b", "s2")
        c = await agents.get("3@c", "3@c", "s3")
        again = await agents.get("1@a", "1@a", "s1")
        assert again is a and a.link is not b.link
        assert [a.label, b.label, c.label] == ["Desktop · voitta-kvm", "Desktop · voitta-kvm (2)", "Desktop · FUSION"]
        assert a.link.client["label"] == a.label and a.link.client["program"] == "Voitta Desktop"
        await agents.forget("2@b")
        assert agents.labels() == ["Desktop · FUSION", "Desktop · voitta-kvm"]
        await agents.close_all()
        assert agents.labels() == []
    asyncio.run(run())


def test_labels_without_a_window_and_with_odd_folder_names():
    assert browser.label_for(None, "abcdef123", set()) == "Desktop · session abcdef"
    assert browser.label_for(None, None, set()) == "Desktop · Desktop"
    assert browser.label_for("notawindow", None, {"Desktop · Desktop"}) == "Desktop · Desktop (2)"


@pytest.mark.parametrize("entry, runs", [
    ({"kind": "subprocess", "subprocess": {"template": "command", "command": ["/Users/x/.local/bin/voitta-browser", "mcp", "--label", "Desktop"]}}, True),
    ({"kind": "subprocess", "subprocess": {"template": "command", "command": "voitta-browser mcp --label Desktop"}}, True),
    ({"kind": "subprocess", "subprocess": {"template": "command", "command": ["voitta-browser", "serve"]}}, False),
    ({"kind": "subprocess", "subprocess": {"template": "npx", "command": ["chrome-devtools-mcp"]}}, False),
    ({"kind": "http", "url": "http://127.0.0.1:8765/mcp"}, False),
])
def test_which_entries_run_voitta_browser(entry, runs):
    assert _runs_voitta_browser(entry) is runs


def test_an_agent_whose_window_closed_is_dropped_and_one_still_open_is_kept(monkeypatch):
    monkeypatch.setattr(browser, "_project_of", lambda w: w)
    open_windows = {"1@a"}
    agents = browser.Agents(alive=lambda key: key in open_windows)
    closed = []

    async def run():
        a = await agents.get("1@a", "1@a", None)
        b = await agents.get("2@b", "2@b", None)
        for x in (a, b):
            async def close(label=x.label):
                closed.append(label)
            x.link.close = close
        await agents.sweep(now=a.last_call + 30)            # half a minute: nothing closes yet
        assert closed == []
        await agents.sweep(now=a.last_call + 120)           # window 2 has no connection left
        assert closed == ["Desktop · 2@b"] and agents.labels() == ["Desktop · 1@a"]
        await agents.sweep(now=a.last_call + browser.IDLE_S + 1)   # still open, but idle for half an hour
        assert closed == ["Desktop · 2@b", "Desktop · 1@a"]
    asyncio.run(run())


def test_a_source_run_leaves_the_native_host_alone_and_a_bundle_registers_itself(monkeypatch, tmp_path):
    import sys as _sys
    calls = []
    monkeypatch.setattr("voitta_browser.install.install", lambda ids, desktop_app=None: calls.append((ids, desktop_app)) or ["m"])
    monkeypatch.setattr("voitta_browser.paths.config", lambda: {})
    assert browser.register_native_host().startswith("not from an app bundle") and calls == []
    app = tmp_path / "Voitta Desktop.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    (app / "Contents" / "MacOS" / "Voitta Desktop").write_text("")
    monkeypatch.setattr(_sys, "argv", [str(app / "Contents" / "MacOS" / "Voitta Desktop")])
    out = browser.register_native_host()
    assert calls == [([browser.DEV_EXTENSION_ID], str(app.resolve()))] and out.startswith("native host: Voitta Desktop.app")


def test_the_mode_is_read_from_where_the_app_keeps_its_config():
    """Was wrong on the first deploy (2026-11-29): read app_ref.config, which the app does not have, so built-in
    mode never switched on."""
    import inspect
    from types import SimpleNamespace
    import app_base
    from mcpproxy.server import browser_settings
    assert "self._config = " in inspect.getsource(app_base.AppBase._init_base)
    assert browser_settings(SimpleNamespace(_config={"voitta_browser": {"mode": "builtin"}})) == {"mode": "builtin"}
    assert browser_settings(SimpleNamespace()) == {}
