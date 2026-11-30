"""The Voitta Browser… window's logic (mcpproxy/browser_setup.py): every state with its message, and Install and Remove
on a throwaway Voitta Browser home and Chrome profile."""
import json
from pathlib import Path

import pytest

from mcpproxy import browser, browser_setup as bs


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """A Mac: Voitta Browser's home, Chrome's NativeMessagingHosts folder, the extension folder, a Voitta Desktop.app."""
    monkeypatch.setenv("VOITTA_BROWSER_HOME", str(tmp_path / "vb"))
    from voitta_browser import install as vb
    monkeypatch.setattr(vb, "target_dirs", lambda browsers, udd: [tmp_path / "chrome" / "NativeMessagingHosts"])
    app = tmp_path / "Voitta Desktop.app"
    exe = app / "Contents" / "MacOS" / "Voitta Desktop"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return app


def connected(monkeypatch, *, build=None, host=None):
    from voitta_browser import link
    rel, _ = bs.shipped()
    p = link.Profile("p1", "Chrome", Path("/x.sock"), "chrome 158", 1, build or rel["version"], host or "")
    monkeypatch.setattr(link, "profiles", lambda: [p])


def test_install_from_nothing_to_ready_and_remove(mac, monkeypatch):
    from voitta_browser import release
    st = bs.state(mac, [])
    assert st.code == "not_set_up" and st.can_install and not st.can_remove
    servers, done = bs.install(mac, [])
    rel, _ = bs.shipped()
    assert release.installed_extension()["version"] == rel["version"]
    assert [s["kind"] for s in servers] == ["voitta_browser"] and servers[0]["prefix"] == "Val"
    assert any("restart Voitta Desktop" in d for d in done)
    assert bs.state(mac, servers).code == "no_extension"
    connected(monkeypatch, host=str(mac / "Contents" / "MacOS" / "Voitta Desktop"))
    st = bs.state(mac, servers)
    assert st.code == "ready" and st.chrome[0]["build"] == rel["version"]
    again, _ = bs.install(mac, servers)                                   # Install again: still one entry
    assert len([s for s in again if s["kind"] == "voitta_browser"]) == 1
    left, done = bs.remove(servers + [{"kind": "http", "prefix": "kvm"}])
    assert left == [{"kind": "http", "prefix": "kvm"}]
    assert not release.extension_dir().exists() and any("chrome://extensions" in d for d in done)
    from voitta_browser import install as vb
    assert vb.owner() is None


def test_a_running_host_that_is_not_this_app_and_a_wrong_build_are_named(mac, monkeypatch):
    servers, _ = bs.install(mac, [])
    connected(monkeypatch, host="/Users/x/.local/share/uv/tools/voitta-browser/bin/python")
    assert bs.state(mac, servers).code == "old_host"
    connected(monkeypatch, host=str(mac / "Contents" / "MacOS" / "Voitta Desktop"), build="0.1.0.1")
    st = bs.state(mac, servers)
    assert st.code == "wrong_build" and "0.1.0.1" in st.message and st.ships in st.message


def test_no_entry_is_named_once_chrome_is_connected(mac, monkeypatch):
    bs.install(mac, [])
    connected(monkeypatch, host=str(mac / "Contents" / "MacOS" / "Voitta Desktop"))
    assert bs.state(mac, []).code == "no_entry"


def test_another_owner_and_another_copy_and_source(mac, tmp_path):
    from voitta_browser import install as vb
    assert bs.state(None, []).code == "source"
    vb.install([browser.EXTENSION_ID])                                  # the kvm.voitta.ai install
    st = bs.state(mac, [])
    assert st.code == "other_owner" and not st.can_install and not st.can_remove
    with pytest.raises(vb.OwnerConflict):
        bs.install(mac, [])
    with pytest.raises(vb.OwnerConflict):
        bs.remove([])
    vb.uninstall()
    bs.install(mac, [])
    other = tmp_path / "Other" / "Voitta Desktop.app"
    (other / "Contents" / "MacOS").mkdir(parents=True)
    (other / "Contents" / "MacOS" / "Voitta Desktop").write_text("")
    st = bs.state(other, [])
    assert st.code == "other_app" and st.can_install


def test_a_damaged_shipped_extension_is_refused_before_anything_changes(mac, monkeypatch, tmp_path):
    rel, z = bs.shipped()
    bad = tmp_path / "vendor"
    bad.mkdir()
    (bad / rel["extension"]["file"]).write_bytes(b"not the zip")
    (bad / "latest.json").write_text(json.dumps(rel))
    monkeypatch.setattr(bs, "VENDOR", bad)
    from voitta_browser import install as vb, release
    with pytest.raises(release.ReleaseError, match="does not match its checksum"):
        bs.install(mac, [])
    assert vb.owner() is None and not release.extension_dir().exists()
