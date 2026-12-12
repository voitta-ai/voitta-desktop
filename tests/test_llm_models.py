"""Model lists: which Codex version the ChatGPT listing is asked as, and the daily re-read."""

import json
import time

import pytest

from llmgw import config, models
from llmgw.web import LlmAccounts


@pytest.fixture
def fresh_version(monkeypatch):
    monkeypatch.setattr(models, "_codex_version", None)


@pytest.mark.parametrize("installed, npm, cached, expected", [
    (None, None, None, models.CODEX_CLIENT_VERSION),        # no Codex here: the newest this build knows
    ("0.181.2", None, None, "0.181.2"),                     # a newer installed CLI sees newer models
    (None, None, "0.175.0", "0.175.0"),                     # not on PATH, but Codex listed models as it
    ("0.175.0", None, "0.181.0", "0.181.0"),
    ("0.150.0", None, "0.160.0", models.CODEX_CLIENT_VERSION),  # an old CLI would hide models
    ("0.99.10", None, None, models.CODEX_CLIENT_VERSION),   # compared as numbers, not text
    # Found 2026-12-12: Codex 0.177.3 installed by npm under nvm (a Node script this app can neither find nor run),
    # and the cache last written by the VS Code extension's own Codex 0.176.0. Listed as 0.176.0, gpt-6.3-astra
    # (listed from 0.177) was missing.
    (None, "0.177.3", "0.176.0", "0.177.3"),
])
def test_codex_version_is_the_newest_of_installed_npm_cached_and_known(monkeypatch, fresh_version, installed, npm, cached, expected):
    monkeypatch.setattr(models, "_installed_codex_version", lambda: installed)
    monkeypatch.setattr(models, "_npm_codex_version", lambda: npm)
    monkeypatch.setattr(models, "_cached_codex_version", lambda: cached)
    assert models.codex_client_version() == expected


def test_npm_codex_version_reads_every_npm_install(monkeypatch, tmp_path):
    """npm writes the version it installed in the package's own package.json: read there, whichever Node installed it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(models, "NPM_GLOBAL_ROOTS", ("~/.nvm/versions/node/*/lib/node_modules", str(tmp_path / "brew" / "lib" / "node_modules")))
    assert models._npm_codex_version() is None

    def install(root, version, name="@openai/codex"):
        pkg = root / "@openai" / "codex" / "package.json"
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_text(json.dumps({"name": name, "version": version}))
        return pkg

    install(tmp_path / ".nvm" / "versions" / "node" / "v20.1.0" / "lib" / "node_modules", "0.150.0")
    install(tmp_path / ".nvm" / "versions" / "node" / "v22.15.0" / "lib" / "node_modules", "0.177.3")
    brew = install(tmp_path / "brew" / "lib" / "node_modules", "0.170.0")
    assert models._npm_codex_version() == "0.177.3"       # the newest of them, by number
    brew.write_text(json.dumps({"name": "@openai/codex", "version": "0.1000.0"}))
    assert models._npm_codex_version() == "0.1000.0"
    brew.write_text(json.dumps({"name": "@openai/codex", "version": "1.0.0-alpha.3"}))
    assert models._npm_codex_version() == "0.177.3"        # not a plain release version: not used
    brew.write_text("{broken")
    assert models._npm_codex_version() == "0.177.3"


def test_codex_version_is_reread_hourly(monkeypatch, fresh_version):
    found = ["0.180.0"]
    monkeypatch.setattr(models, "_installed_codex_version", lambda: found[0])
    monkeypatch.setattr(models, "_cached_codex_version", lambda: None)
    assert models.codex_client_version() == "0.180.0"
    found[0] = "0.190.0"
    assert models.codex_client_version() == "0.180.0"
    now = time.time()
    monkeypatch.setattr(models.time, "time", lambda: now + 3601)
    assert models.codex_client_version() == "0.190.0"


def test_cached_codex_version_reads_codex_own_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert models._cached_codex_version() is None
    cache = tmp_path / ".codex" / "models_cache.json"
    cache.parent.mkdir()
    for content, expected in ((json.dumps({"client_version": "0.181.0", "models": []}), "0.181.0"),
                              (json.dumps({"client_version": "latest"}), None),
                              (json.dumps(["not", "a", "dict"]), None),
                              ("{broken", None)):
        cache.write_text(content)
        assert models._cached_codex_version() == expected


def test_stale_model_lists_are_reread_daily(tmp_path, monkeypatch):
    llm = LlmAccounts(18999, data_dir=tmp_path / "llm")
    fetched = []
    monkeypatch.setattr(llm, "_fetch_catalog_soon", fetched.append)
    store = llm.store
    now = time.time()
    for key, age in (("never", None), ("fresh", 3600), ("old", config.CATALOG_MAX_AGE_S + 60),
                     ("signedout", config.CATALOG_MAX_AGE_S + 60)):
        account, _ = store.upsert("deepseek", key, key, {"api_key": "sk"})
        if age is not None:
            store.set_catalog(account["id"], {**models.stamp([]), "fetched_at": now - age})
    store.set_status("deepseek:signedout", "needs_login", "expired")

    assert llm._refresh_stale_catalogs() == ["deepseek:never", "deepseek:old"]
    assert fetched == ["deepseek:never", "deepseek:old"]
