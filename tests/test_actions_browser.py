"""Settings → Actions → Voitta Browser: the card's state, Install and Remove, without AppKit."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

from mcpproxy import browser, browser_setup


@pytest.fixture
def host(monkeypatch):
    import runtime as runtime_mod
    import ui.actions as actions_mod
    from runtime import AsyncRuntime

    rt = AsyncRuntime()
    rt.start()
    monkeypatch.setattr(runtime_mod, "runtime", rt)
    monkeypatch.setattr(actions_mod, "runtime", rt)

    results = concurrent.futures.Future()

    class Host(actions_mod.ActionsMixin):
        mcp_servers: list[dict] = []
        _config: dict = {"mcp_servers": []}
        applied: list[dict] = []

        def _apply_settings(self, cfg):
            self.applied.append(cfg)
            self.mcp_servers = cfg["mcp_servers"]

        def _push_actions(self, name=None, result=None):
            if name and not results.done():
                results.set_result((name, result))

    # _browser_done is @on_main_thread (AppKit); run it inline here.
    monkeypatch.setattr(Host, "_browser_done", actions_mod.ActionsMixin._browser_done.__wrapped__, raising=False)
    h = Host()
    h.results = results
    yield h
    rt.shutdown(timeout=5.0)


def test_state_is_shown_never_raised(host, monkeypatch):
    def broken(*_):
        raise FileNotFoundError("vendor/voitta-browser/latest.json")
    monkeypatch.setattr(browser_setup, "state", broken)
    s = host._browser_state()
    assert s["code"] == "error" and "latest.json" in s["message"] and not s["can_install"]


def test_install_saves_the_server_list(host, monkeypatch):
    entry = {"name": "Voitta Browser", "kind": browser.KIND}
    monkeypatch.setattr(browser, "this_app", lambda: Path("/Applications/Voitta Desktop.app"))
    monkeypatch.setattr(browser_setup, "install", lambda app, servers: (servers + [entry], ["extension", "host"]))
    host._run_action("browser_install")
    name, result = host.results.result(timeout=10)
    assert name == "browser_install" and result["ok"]
    assert [s["step"] for s in result["steps"]] == ["extension", "host"]
    assert host.applied[-1]["mcp_servers"] == [entry] and host.mcp_servers == [entry]
    assert "browser_install" not in host._actions_busy


def test_install_from_source_says_why(host, monkeypatch):
    monkeypatch.setattr(browser, "this_app", lambda: None)
    monkeypatch.setattr(browser, "setup_problem", lambda app: "runs from source")
    host._run_action("browser_install")
    name, result = host.results.result(timeout=10)
    assert not result["ok"] and "runs from source" in result["message"] and host.applied == []
