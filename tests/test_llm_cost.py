"""Per-request cost: what Venice billed, what the token counts predict, and the no-cache price."""

import pytest

from llmgw import models
from tests.test_llm_routing import env, use  # noqa: F401  (fixture)

PRICE = {"input": 1.25, "cache_input": 0.125, "output": 2.5}  # USD per million, like Venice lists them


def test_venice_prices_in_the_listing():
    data = {"data": [{"id": "m", "type": "text", "model_spec": {
        "capabilities": {"supportsFunctionCalling": True},
        "pricing": {"input": {"usd": 1.25, "diem": 1.25}, "cache_input": {"usd": 0.125, "diem": 0.125},
                    "output": {"usd": 2.5, "diem": 2.5}}}}]}
    assert models._openai(data, {"provider": "venice"})[0]["price"] == PRICE
    no_price = {"data": [{"id": "m", "type": "text", "model_spec": {"capabilities": {"supportsFunctionCalling": True}}}]}
    assert models._openai(no_price, {"provider": "venice"})[0]["price"] is None


def test_cost_record_math():
    usage = {"input_tokens": 10_000, "cache_read_input_tokens": 90_000, "output_tokens": 1_000}
    c = models.cost_record({"price": PRICE}, usage, {"usd": 0.02, "diem": 0}, "16.2")
    # 10k fresh at 1.25 + 90k read at 0.125 + 1k out at 2.5 = 0.0125 + 0.01125 + 0.0025
    assert c["list_usd"] == pytest.approx(0.02625)
    # everything fresh: 100k at 1.25 + 1k at 2.5
    assert c["no_cache_usd"] == pytest.approx(0.1275)
    assert c["billed_usd"] == 0.02 and c["balance_usd"] == 16.2 and "billed_diem" not in c

    # Paid partly in DIEM: both count, and the DIEM share is kept.
    c = models.cost_record(None, usage, {"usd": 0.01, "diem": 0.005}, None)
    assert c == {"billed_usd": 0.015, "billed_diem": 0.005}

    # A cache write with no listed write price is priced as fresh input.
    c = models.cost_record({"price": PRICE}, {"input_tokens": 0, "cache_creation_input_tokens": 1_000_000,
                                              "output_tokens": 0}, None, None)
    assert c == {"list_usd": 1.25, "no_cache_usd": 1.25}

    assert models.cost_record(None, usage, None, None) is None


async def test_cost_reaches_the_request_log_and_journal(env):  # noqa: F811
    fake, store, client, base = env
    account, _ = use(store, "venice", "k", "v", {"api_key": "sk"}, base_url=f"{base}/v1",
                     models={"big": "m", "small": "m"})
    store.set_catalog(account["id"], models.stamp([{"id": "m", "name": "m", "efforts": [], "default_effort": None,
                                                     "description": None, "context_window": None, "price": PRICE}]))
    fake.chat_usage = {"prompt_tokens": 100_000, "completion_tokens": 1_000,
                       "prompt_tokens_details": {"cached_tokens": 90_000}}
    fake.chat_cost = {"usd": 0.02625, "diem": 0}
    fake.balance_header = "16.22604346"

    body = {"model": "claude-sonnet-4-5", "max_tokens": 100, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    r = await client.post("/v1/messages", json=body, headers={"x-claude-code-session-id": "0123456789abcdef"})
    assert r.status == 200
    await r.read()

    state = await (await client.get("/_voitta/llm/api/state")).json()
    cost = state["requests"][0]["cost"]
    assert cost == {"billed_usd": 0.02625, "list_usd": pytest.approx(0.02625),
                    "no_cache_usd": pytest.approx(0.1275), "balance_usd": 16.22604346}
