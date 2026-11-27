"""Services: the providers the LLMs page offers, added and removed by the user; Venice."""

import json
import socket

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from llmgw import models, providers
from llmgw.translate_chat import to_chat_request
from llmgw.web import LlmAccounts
from proxy import AnthropicProxy
from tests.llm_fake_upstream import FakeUpstream

API = "/_voitta/llm/api"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def page(tmp_path):
    fake = TestServer(FakeUpstream().app())
    await fake.start_server()
    port = _free_port()
    llm = LlmAccounts(port, data_dir=tmp_path / "llm")
    proxy = AnthropicProxy(middlewares=[], port=port, upstream_url=str(fake.make_url("")), llm=llm)
    await proxy.start()
    http = aiohttp.ClientSession(base_url=f"http://127.0.0.1:{port}")
    yield http, llm, tmp_path / "llm"
    await http.close()
    await proxy.stop()
    await fake.close()


async def _state(http):
    async with http.get(f"{API}/state") as r:
        assert r.status == 200
        return await r.json()


async def test_venice_is_a_builtin_service(page):
    http, _, _ = page
    state = await _state(http)
    venice = next(s for s in state["services"] if s["id"] == "venice")
    assert venice == {"id": "venice", "label": "Venice AI (API key)", "kind": "openai_chat", "auth": "api_key",
                      "base_url": "https://api.venice.ai/api/v1", "builtin": True, "hidden": False, "accounts": 0}


async def test_add_account_then_remove_and_restore_services(page, monkeypatch):
    http, llm, data_dir = page
    monkeypatch.setattr(llm, "_fetch_catalog_soon", lambda _id: None)

    async with http.post(f"{API}/services", json={"label": "Groq", "kind": "openai_chat",
                                                  "base_url": "https://api.groq.com/openai/v1/"}) as r:
        assert r.status == 200
        sid = (await r.json())["id"]
    assert sid == "svc-groq"
    async with http.post(f"{API}/services", json={"label": "groq", "kind": "openai_chat",
                                                  "base_url": "https://x"}) as r:
        assert r.status == 400 and "already" in (await r.json())["error"]
    async with http.post(f"{API}/services", json={"label": "Sub", "kind": "openai_codex",
                                                  "base_url": "https://x"}) as r:
        assert r.status == 400

    key = "gsk_0123456789abcdefFULLKEY"
    async with http.post(f"{API}/accounts", json={"provider": sid, "api_key": key, "label": "G"}) as r:
        assert r.status == 200, await r.text()
    state = await _state(http)
    account = next(a for a in state["accounts"] if a["provider"] == sid)
    assert account["api_key"] == key                       # visible in full, as asked
    assert account["base_url"] == "https://api.groq.com/openai/v1"
    assert next(s for s in state["services"] if s["id"] == sid)["accounts"] == 1

    async with http.delete(f"{API}/services/{sid}") as r:  # still has an account
        assert r.status == 409
    async with http.delete(f"{API}/accounts/{account['id']}") as r:
        assert r.status == 200
    async with http.delete(f"{API}/services/{sid}") as r:
        assert r.status == 200
    assert sid not in {s["id"] for s in (await _state(http))["services"]}

    # A built-in API-key service is hidden, refuses new accounts, and comes back.
    async with http.delete(f"{API}/services/mistral") as r:
        assert r.status == 200
    assert next(s for s in (await _state(http))["services"] if s["id"] == "mistral")["hidden"]
    async with http.post(f"{API}/accounts", json={"provider": "mistral", "api_key": "k" * 20}) as r:
        assert r.status == 400
    saved = json.loads((data_dir / "services.json").read_text())
    assert saved == {"custom": {}, "hidden": ["mistral"]}
    async with http.post(f"{API}/services/mistral/restore") as r:
        assert r.status == 200
    assert not next(s for s in (await _state(http))["services"] if s["id"] == "mistral")["hidden"]

    # Subscriptions log in rather than take a key: never removable.
    async with http.delete(f"{API}/services/claude") as r:
        assert r.status == 400


async def test_services_api_refuses_other_sites(page):
    http, _, _ = page
    async with http.post(f"{API}/services", headers={"Origin": "https://evil.example"},
                         json={"label": "X", "kind": "openai_chat", "base_url": "https://x"}) as r:
        assert r.status == 403
    # The state (which holds keys in full) answers only to a localhost Host.
    async with http.get(f"{API}/state", headers={"Host": "rebind.evil.example"}) as r:
        assert r.status == 403


def test_custom_services_survive_a_restart(tmp_path):
    LlmAccounts(18999, data_dir=tmp_path / "llm")
    sid = providers.SERVICES.add("Local vLLM", "openai_chat", "http://10.0.0.5:8000/v1")
    providers.SERVICES.remove("deepseek")
    providers.SERVICES.custom, providers.SERVICES.hidden = {}, set()
    LlmAccounts(18999, data_dir=tmp_path / "llm")
    assert providers.preset(sid)["base_url"] == "http://10.0.0.5:8000/v1"
    assert "deepseek" not in providers.SERVICES.visible() and providers.preset("deepseek")


VENICE_MODELS = {"object": "list", "type": "text", "data": [
    {"id": "big-one", "type": "text", "context_length": 200000, "model_spec": {
        "name": "Big One", "description": "frontier", "availableContextTokens": 200000,
        "capabilities": {"supportsFunctionCalling": True, "supportsReasoningEffort": True,
                         "reasoningEffortOptions": ["low", "medium", "high"], "defaultReasoningEffort": "medium"}}},
    {"id": "no-tools", "type": "text", "model_spec": {"name": "No Tools", "capabilities": {}}},
    {"id": "gone", "type": "text", "model_spec": {"name": "Gone", "offline": True,
                                                  "capabilities": {"supportsFunctionCalling": True}}},
    {"id": "a-small-flash", "type": "text", "model_spec": {"name": "Small Flash", "description": "fast",
                                                           "capabilities": {"supportsFunctionCalling": True}}},
]}


def test_venice_model_list():
    listed = models._openai(VENICE_MODELS, {"provider": "venice"})
    assert [m["id"] for m in listed] == ["big-one", "a-small-flash"]   # Venice's order, tool-capable only
    assert listed[0] == {"id": "big-one", "name": "Big One", "efforts": ["low", "medium", "high"],
                         "default_effort": "medium", "description": "frontier", "context_window": 200000,
                         "max_images": 0, "price": None}
    assert listed[1]["efforts"] == [] and listed[1]["default_effort"] is None
    assert models.suggest(listed) == {"big": "big-one", "small": "a-small-flash"}


def test_venice_request_shape():
    account = {"provider": "venice", "options": {}, "label": "V", "catalog": {"models": models._openai(
        VENICE_MODELS, {"provider": "venice"})}}
    body = {"model": "claude-sonnet-4-5", "max_tokens": 500, "stream": True,
            "messages": [{"role": "user", "content": "hi"}], "output_config": {"effort": "high"}}
    req = to_chat_request(body, account, "big-one")
    assert req["max_completion_tokens"] == 500 and "max_tokens" not in req
    assert req["venice_parameters"] == {"include_venice_system_prompt": False, "strip_thinking_response": True}
    assert req["reasoning_effort"] == "high"
