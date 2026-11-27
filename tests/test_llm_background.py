"""Background (Haiku) requests answered by another account than the window's."""

import time

from llmgw.store import AS_IS
from tests.test_llm_routing import env, use  # noqa: F401  (fixture)

API = "/_voitta/llm/api"


def haiku(stream=False):
    return {"model": "claude-haiku-4-5-20251001", "max_tokens": 50, "stream": stream,
            "messages": [{"role": "user", "content": "title this"}]}


def sonnet():
    return {**haiku(), "model": "claude-sonnet-4-5"}


async def _patch(client, account_id, models):
    return await client.patch(f"{API}/accounts/{account_id}", json={"models": models})


async def test_background_via_claude_subscription(env):  # noqa: F811
    fake, store, client, base = env
    claude, _ = store.upsert("claude", "u:o", "me@x.com",
                             {"access_token": "sub-token", "refresh_token": "r", "expires_at": time.time() + 3600})
    store.update_settings(claude["id"], base_url=base)
    venice, _ = use(store, "venice", "k", "Venice", {"api_key": "sk-v"}, base_url=f"{base}/v1",
                    models={"big": "big-model", "small": "small-model"})

    r = await _patch(client, venice["id"], {"big": "big-model", "small": "", "small_via": claude["id"]})
    assert r.status == 200, await r.text()
    assert store.get(venice["id"])["models"] == {"big": "big-model", "small": "", "small_via": claude["id"]}

    # Haiku: to the Claude subscription, with its login, the model unchanged.
    r = await client.post("/v1/messages", json=haiku())
    assert r.status == 200, await r.text()
    sent = fake.requests[-1]
    assert sent["path"] == "/v1/messages"
    assert sent["headers"]["Authorization"] == "Bearer sub-token"
    assert sent["body"]["model"] == "claude-haiku-4-5-20251001"

    # Main stays on Venice.
    r = await client.post("/v1/messages", json=sonnet())
    assert r.status == 200
    assert fake.requests[-1]["path"] == "/v1/chat/completions"
    assert fake.requests[-1]["body"]["model"] == "big-model"

    state = await (await client.get(f"{API}/state")).json()
    haiku_row = state["requests"][1]
    assert haiku_row["account"] == "Venice" and haiku_row["via"] == "me@x.com"
    assert "Background via me@x.com" in haiku_row["notes"]

    # A named model on that account is sent as named.
    await _patch(client, venice["id"], {"big": "big-model", "small": "claude-haiku-4-5", "small_via": claude["id"]})
    await client.post("/v1/messages", json=haiku())
    assert fake.requests[-1]["body"]["model"] == "claude-haiku-4-5"


async def test_background_via_another_api_key_account(env):  # noqa: F811
    fake, store, client, base = env
    mistral, _ = store.upsert("mistral", "k", "Mistral", {"api_key": "sk-m"}, base_url=f"{base}/v1",
                              models={"big": "mistral-large", "small": "mistral-small"})
    venice, _ = use(store, "venice", "k", "Venice", {"api_key": "sk-v"}, base_url=f"{base}/v1",
                    models={"big": "big-model", "small": ""})
    await _patch(client, venice["id"], {"big": "big-model", "small": "ministral-8b", "small_via": mistral["id"]})

    r = await client.post("/v1/messages", json=haiku(stream=True))
    assert r.status == 200
    await r.read()
    sent = fake.requests[-1]
    assert sent["headers"]["Authorization"] == "Bearer sk-m"
    assert sent["body"]["model"] == "ministral-8b"          # the pick, not Mistral's own Background mapping


async def test_background_via_as_is(env):  # noqa: F811
    fake, store, client, base = env
    venice, _ = use(store, "venice", "k", "Venice", {"api_key": "sk-v"}, base_url=f"{base}/v1",
                    models={"big": "big-model", "small": ""})
    await _patch(client, venice["id"], {"big": "big-model", "small": "", "small_via": AS_IS})

    r = await client.post("/v1/messages", json=haiku(), headers={"authorization": "Bearer claude-code-token"})
    assert r.status == 200
    sent = fake.requests[-1]
    assert sent["path"] == "/v1/messages"
    assert {k.lower(): v for k, v in sent["headers"].items()}["authorization"] == "Bearer claude-code-token"   # Claude Code's own login, untouched
    assert sent["body"]["model"] == "claude-haiku-4-5-20251001"


async def test_background_validation_and_removed_account(env):  # noqa: F811
    fake, store, client, base = env
    mistral, _ = store.upsert("mistral", "k", "Mistral", {"api_key": "sk-m"}, base_url=f"{base}/v1",
                              models={"big": "a", "small": "b"})
    venice, _ = use(store, "venice", "k", "Venice", {"api_key": "sk-v"}, base_url=f"{base}/v1",
                    models={"big": "big-model", "small": "own-small"})

    assert (await _patch(client, venice["id"], {"big": "x", "small": "y", "small_via": "nope:1"})).status == 400
    assert (await _patch(client, venice["id"], {"big": "x", "other": "y"})).status == 400

    # Picking the account itself drops the redirect.
    await _patch(client, venice["id"], {"big": "big-model", "small": "own-small", "small_via": venice["id"]})
    assert "small_via" not in store.get(venice["id"])["models"]

    await _patch(client, venice["id"], {"big": "big-model", "small": "", "small_via": mistral["id"]})
    store.delete(mistral["id"])
    r = await client.post("/v1/messages", json=haiku())
    assert r.status == 409 and r.headers.get("x-should-retry") == "false"
    assert "no longer exists" in (await r.text())

    # A model list re-read does not fill an empty Background that comes from elsewhere.
    store.fill_models(venice["id"], {"big": "suggested-big", "small": "suggested-small"})
    assert store.get(venice["id"])["models"]["small"] == ""
