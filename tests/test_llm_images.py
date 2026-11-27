"""Image limits on routed accounts: the newest N images stay, older ones go by reference."""

import base64
import json

import pytest

from llmgw import images, models
from optimizers.image import _image_hash, vt_object_store
from tests.test_llm_routing import env, use  # noqa: F401  (fixture)

VT_TOOL = {"name": "mcp__voitta__get_vt_object", "description": "fetch", "input_schema": {"type": "object"}}
BASH = {"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {}}}


def img(n: int) -> dict:
    data = base64.b64encode(f"picture-{n}".encode() * 8).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def request(n_images: int, *, tools=(BASH, VT_TOOL)) -> dict:
    """Images 0..n-1 spread over user turns and a tool result, oldest first."""
    pics = [img(i) for i in range(n_images)]
    half = n_images // 2
    return {"model": "claude-sonnet-4-5", "max_tokens": 100, "stream": False, "tools": list(tools),
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "look"}, *pics[:half]]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": pics[half:-1]},
                                             pics[-1], {"type": "text", "text": "and this"}]},
            ]}


def kept(body: dict) -> list[str]:
    """Which pictures are still images, by their number, oldest first."""
    out = []
    for i in range(50):
        if json.dumps(img(i)["source"]["data"]) in json.dumps(body):
            out.append(i)
    return out


# ---- unit ------------------------------------------------------------------

def test_trim_keeps_the_newest_and_stores_the_rest():
    body = request(6)
    assert images.trim(body, 4) == 2
    assert kept(body) == [2, 3, 4, 5]
    text = json.dumps(body)
    assert text.count("get_vt_object(hash=") == 2 and "takes 4 images at a time" in text
    assert vt_object_store[_image_hash(img(0))]["data"] == img(0)   # fetchable by reference
    assert images.trim(body, 4) == 0  # already within the limit


def test_no_fetch_hint_without_the_tool_or_for_a_blind_model():
    body = request(3, tools=(BASH,))
    images.trim(body, 1)
    assert "get_vt_object" not in json.dumps(body) and "over this model's limit of 1 images" in json.dumps(body)
    body = request(3)
    images.trim(body, 0)
    msgs = json.dumps(body["messages"])
    assert kept(body) == [] and "cannot see images" in msgs and "get_vt_object" not in msgs


def test_refusal_wordings():
    assert images.refused_limit("This request has more images than the limit of 4. Send fewer") == 4
    assert images.refused_limit("You can send at most 10 images per request") == 10
    assert images.refused_limit("rate limited") is None


def test_limit_sources_lowest_wins():
    account = {"options": {}, "catalog": {"models": [{"id": "m", "max_images": 10}]}}
    assert images.limit_for(account, "m") == (10, "listed")
    assert images.limit_for(account, "other") == (None, "none")
    account["image_limits"] = {"m": {"limit": 4, "at": 0}}
    assert images.limit_for(account, "m") == (4, "learned")
    account["options"]["max_images"] = 8
    assert images.limit_for(account, "m") == (4, "learned")        # a refusal beats a higher setting
    account["options"]["max_images"] = 2
    assert images.limit_for(account, "m") == (2, "set")
    account["options"]["max_images"] = 0
    assert images.limit_for(account, "other") == (0, "set")


def test_venice_listing_gives_the_number():
    caps = lambda **c: {"id": "x", "type": "text", "model_spec": {"capabilities": {"supportsFunctionCalling": True, **c}}}
    listed = models._openai({"data": [caps(supportsVision=True, supportsMultipleImages=True, maxImages=10),
                                      caps(supportsVision=True), caps()]}, {"provider": "venice"})
    assert [m["max_images"] for m in listed] == [10, 1, 0]


# ---- through the proxy ---------------------------------------------------------

def _sent_images(fake) -> int:
    from tests.llm_fake_upstream import _count_images
    return _count_images(fake.requests[-1]["body"])


@pytest.mark.parametrize("provider, path, model", [
    ("venice", "/v1", "big-vision"),          # translated to Chat Completions
    ("deepseek", "/anthropic", "big-vision"),  # Anthropic-shaped pass-through
])
async def test_refusal_is_learned_and_retried_silently(env, provider, path, model):  # noqa: F811
    fake, store, client, base = env
    account, _ = use(store, provider, "k", "acct", {"api_key": "sk"}, base_url=base + path,
                     models={"big": model, "small": model})
    fake.image_limit = 4

    r = await client.post("/v1/messages", json=request(6))
    assert r.status == 200, await r.text()
    assert len(fake.requests) == 2 and _sent_images(fake) == 4      # refused once, then trimmed
    assert store.get(account["id"])["image_limits"][model]["limit"] == 4

    r = await client.post("/v1/messages", json=request(7))
    assert r.status == 200
    assert len(fake.requests) == 3 and _sent_images(fake) == 4      # learned: trimmed up front

    state = await (await client.get("/_voitta/llm/api/state")).json()
    view = next(a for a in state["accounts"] if a["id"] == account["id"])
    assert view["images"]["models"][0] == {"tier": "big", "model": model, "limit": 4, "source": "learned",
                                           "learned": store.get(account["id"])["image_limits"][model]}
    assert "3 older images sent by reference (limit 4, learned)" in state["requests"][0]["notes"]

    r = await client.post(f"/_voitta/llm/api/accounts/{account['id']}/image-limits/forget", json={"model": model})
    assert r.status == 200 and model not in store.get(account["id"])["image_limits"]


async def test_setting_from_the_page(env):  # noqa: F811
    fake, store, client, base = env
    account, _ = use(store, "venice", "k", "v", {"api_key": "sk"}, base_url=f"{base}/v1",
                     models={"big": "m", "small": "m"})
    url = f"/_voitta/llm/api/accounts/{account['id']}"
    assert (await client.patch(url, json={"options": {"max_images": "lots"}})).status == 400
    assert (await client.patch(url, json={"options": {"max_images": 2}})).status == 200

    r = await client.post("/v1/messages", json=request(5))
    assert r.status == 200 and len(fake.requests) == 1 and _sent_images(fake) == 2

    assert (await client.patch(url, json={"options": {"max_images": "auto"}})).status == 200
    await client.post("/v1/messages", json=request(5))
    assert _sent_images(fake) == 5                                  # nothing known: no limit


async def test_as_is_is_untouched(env):  # noqa: F811
    fake, store, client, base = env
    fake.image_limit = 1
    r = await client.post("/v1/messages", json=request(3))
    assert r.status == 400                                          # not routed: Voitta doesn't touch it
    assert _sent_images(fake) == 3
