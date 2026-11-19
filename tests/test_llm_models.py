"""Model lists: which Codex version the ChatGPT listing is asked as, and the daily re-read."""

import json
import time

import pytest

from llmgw import config, models
from llmgw.web import LlmAccounts


@pytest.fixture
def fresh_version(monkeypatch):
    monkeypatch.setattr(models, "_codex_version", None)


@pytest.mark.parametrize("installed, cached, expected", [
    (None, None, models.CODEX_CLIENT_VERSION),        # no Codex here: the newest this build knows
    ("0.181.2", None, "0.181.2"),                     # a newer installed CLI sees newer models
    (None, "0.175.0", "0.175.0"),                     # not on PATH, but Codex listed models as it
    ("0.175.0", "0.181.0", "0.181.0"),
    ("0.150.0", "0.160.0", models.CODEX_CLIENT_VERSION),  # an old CLI would hide models
    ("0.99.10", None, models.CODEX_CLIENT_VERSION),   # compared as numbers, not text
])
def test_codex_version_is_the_newest_of_installed_cached_and_known(monkeypatch, fresh_version, installed, cached, expected):
    monkeypatch.setattr(models, "_installed_codex_version", lambda: installed)
    monkeypatch.setattr(models, "_cached_codex_version", lambda: cached)
    assert models.codex_client_version() == expected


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
