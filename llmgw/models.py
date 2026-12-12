"""Model catalogs: what each account's provider can actually serve.

Fetched from the provider (with the account's own credentials) when an
account is added and on demand from the UI, then kept on the account as
``catalog``. The UI fills its model menus from it, and the Codex adapter
uses the per-model reasoning levels to reject an effort the model lacks.

Catalog entry: ``{"id", "name", "efforts": [...], "default_effort",
"description", "context_window"}``; ``efforts`` is empty for models without
adjustable reasoning, ``description``/``context_window`` are None when the
provider doesn't say. Order is the provider's own (OpenAI ranks by priority).
"""

import re
import time

import aiohttp

from . import oauth, providers
from .common import Unsupported

# OpenAI lists a model to a Codex client only from the version that knows it
# (gpt-6.2-* appear from 0.170.0, not to 0.160.0). Ask as the Codex CLI the
# user has installed; without one, as the newest version this build knows.
CODEX_CLIENT_VERSION = "0.170.0"
_codex_version: tuple[float, str] | None = None   # (read at, version)
_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split("."))


def codex_client_version() -> str:
    """The installed Codex CLI's version (re-read hourly), never older than
    CODEX_CLIENT_VERSION: an old CLI would hide models the account has."""
    global _codex_version
    if _codex_version and time.time() - _codex_version[0] < 3600:
        return _codex_version[1]
    version = CODEX_CLIENT_VERSION
    for found in (_installed_codex_version(), _npm_codex_version(), _cached_codex_version()):
        if found and _version_key(found) > _version_key(version):
            version = found
    _codex_version = (time.time(), version)
    return version


# Where npm keeps globally installed packages: every Node that nvm installed, Homebrew's Node, the system's.
NPM_GLOBAL_ROOTS = ("~/.nvm/versions/node/*/lib/node_modules", "/opt/homebrew/lib/node_modules",
                    "/usr/local/lib/node_modules", "~/.npm-global/lib/node_modules")


def _npm_codex_version() -> str | None:
    """The newest Codex CLI npm has installed (`npm install -g @openai/codex`), from the version npm wrote in its
    package.json. Read, not run: the CLI is a Node script, and the Node it needs is often not on this app's PATH
    (found 2026-12-12: Codex 0.177.3 under nvm was missed, and gpt-6.3-astra with it)."""
    import glob
    import json
    import os
    best = None
    for root in NPM_GLOBAL_ROOTS:
        for pkg in glob.glob(os.path.join(os.path.expanduser(root), "@openai", "codex", "package.json")):
            try:
                with open(pkg) as f:
                    v = json.load(f).get("version")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(v, str) and _VERSION_RE.fullmatch(v) and (best is None or _version_key(v) > _version_key(best)):
                best = v
    return best


def _installed_codex_version() -> str | None:
    import os
    import shutil
    import subprocess
    path = os.pathsep.join([os.environ.get("PATH", "")] + [os.path.expanduser(d) for d in (
        "~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")])
    codex = shutil.which("codex", path=path)
    if not codex:
        return None
    try:
        out = subprocess.run([codex, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = _VERSION_RE.search(out)
    return m.group(1) if m else None


def _cached_codex_version() -> str | None:
    """The version Codex itself last listed models as (~/.codex/models_cache.json):
    found even when `codex` isn't on any PATH this app can see."""
    import json
    import os
    try:
        with open(os.path.expanduser("~/.codex/models_cache.json")) as f:
            v = json.load(f).get("client_version")
    except (OSError, ValueError, AttributeError):
        return None
    return v if isinstance(v, str) and _VERSION_RE.fullmatch(v) else None
# Claude Code's /effort levels, weakest first. Provider levels are matched
# against this order when a requested level isn't supported.
EFFORT_ORDER = ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
OPENAI_CHAT_EFFORTS = ["minimal", "low", "medium", "high"]


class CatalogError(Exception):
    pass


async def fetch(http: aiohttp.ClientSession, account: dict, creds: dict) -> list[dict]:
    kind = account["kind"]
    base = account["base_url"].rstrip("/")
    if kind == "openai_codex":
        return await _codex(http, base, creds)
    if kind == "anthropic_oauth":
        headers = {"Authorization": f"Bearer {creds['access_token']}", "anthropic-beta": oauth.OAUTH_BETA,
                   "anthropic-version": "2023-06-01"}
        return _anthropic(await _get(http, f"{base}/v1/models?limit=1000", headers))
    if kind == "anthropic_compat":
        headers = {"x-api-key": creds["api_key"], "Authorization": f"Bearer {creds['api_key']}",
                   "anthropic-version": "2023-06-01"}
        if providers.option(account, "models_listing") == "openai_root":
            # DeepSeek lists models only at the root of its OpenAI-style API.
            root = base.removesuffix("/anthropic")
            return _openai(await _get(http, f"{root}/models", headers), account)
        return _anthropic(await _get(http, f"{base}/v1/models?limit=1000", headers))
    if kind == "openai_chat":
        return _openai(await _get(http, f"{base}/models", {"Authorization": f"Bearer {creds['api_key']}"}), account)
    raise CatalogError(f"no model listing for {kind}")


async def _get(http, url, headers) -> dict:
    async with http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status != 200:
            raise CatalogError(f"{url} returned {r.status}: {(await r.text())[:200]}")
        return await r.json(content_type=None)


async def _codex(http, base, creds) -> list[dict]:
    headers = {"Authorization": f"Bearer {creds['access_token']}",
               "chatgpt-account-id": creds.get("account_id") or "", "originator": "codex_cli_rs"}
    import asyncio
    version = await asyncio.to_thread(codex_client_version)
    data = await _get(http, f"{base}/models?client_version={version}", headers)
    models = sorted((m for m in data.get("models", []) if m.get("visibility", "list") == "list"),
                    key=lambda m: m.get("priority", 999))
    out = []
    for m in models:
        levels = [lv["effort"] if isinstance(lv, dict) else lv for lv in m.get("supported_reasoning_levels") or []]
        out.append({"id": m["slug"], "name": m.get("display_name") or m["slug"],
                    "efforts": levels, "default_effort": m.get("default_reasoning_level"),
                    "description": m.get("description"), "context_window": m.get("context_window")})
    return out


def _anthropic(data: dict) -> list[dict]:
    return [{"id": m["id"], "name": m.get("display_name") or m["id"], "efforts": [], "default_effort": None,
             "description": None, "context_window": m.get("max_input_tokens")}
            for m in data.get("data", [])]


def _openai(data: dict, account: dict) -> list[dict]:
    out = []
    for m in data.get("data", []):
        caps = m.get("capabilities")
        if caps and not (caps.get("completion_chat") and caps.get("function_calling", True)):
            continue  # Mistral lists embedding/OCR models too; Claude Code needs chat + tools
        mid = m["id"]
        if spec := m.get("model_spec"):
            # Venice: name, description and capabilities sit in model_spec.
            vcaps = spec.get("capabilities") or {}
            if m.get("type", "text") != "text" or not vcaps.get("supportsFunctionCalling") or spec.get("offline"):
                continue
            efforts = (vcaps.get("reasoningEffortOptions") or []) if vcaps.get("supportsReasoningEffort") else []
            out.append({"id": mid, "name": spec.get("name") or mid, "efforts": list(efforts),
                        "default_effort": vcaps.get("defaultReasoningEffort") if efforts else None,
                        "description": spec.get("description") or None,
                        "context_window": spec.get("availableContextTokens") or m.get("context_length"),
                        "max_images": _venice_max_images(vcaps),
                        "price": _venice_price(spec.get("pricing"))})
            continue
        reasoning = account["provider"] == "openai_api" and mid.startswith(("gpt-5", "o1", "o3", "o4"))
        out.append({"id": mid, "name": m.get("name") or mid,
                    "efforts": OPENAI_CHAT_EFFORTS if reasoning else [], "default_effort": "medium" if reasoning else None,
                    "description": m.get("description") or None,
                    "context_window": m.get("max_context_length") or m.get("context_length")})
    if not any(m.get("model_spec") for m in data.get("data", [])):
        out.sort(key=lambda m: m["id"])  # Venice's own order is its ranking; keep it
    return out


def _venice_price(pricing) -> dict | None:
    """USD per million tokens, as Venice lists it: input, cache_input,
    cache_write (absent when Venice names none) and output."""
    if not isinstance(pricing, dict):
        return None
    out = {}
    for k in ("input", "cache_input", "cache_write", "output"):
        usd = (pricing.get(k) or {}).get("usd") if isinstance(pricing.get(k), dict) else None
        if isinstance(usd, (int, float)):
            out[k] = usd
    return out if "input" in out and "output" in out else None


def cost_record(entry_model: dict | None, usage: dict, billed: dict | None, balance: str | None) -> dict | None:
    """What one request cost: as billed by the provider, as its token counts
    predict at list prices, and as it would have cost with no cache.

    Billed is Venice's own ``cost`` (USD plus DIEM, which Venice prices 1:1).
    The list and no-cache figures need the model's prices; with them, a
    billed figure far from the list one means the cache was not billed the way
    the token counts say."""
    out = {}
    if isinstance(billed, dict) and any(isinstance(billed.get(k), (int, float)) for k in ("usd", "diem")):
        out["billed_usd"] = round(sum(billed.get(k) or 0 for k in ("usd", "diem")), 8)
        if billed.get("diem"):
            out["billed_diem"] = billed["diem"]
    price = (entry_model or {}).get("price")
    if price:
        fresh = usage.get("input_tokens", 0)
        read = usage.get("cache_read_input_tokens", 0)
        written = usage.get("cache_creation_input_tokens", 0)
        output = usage.get("output_tokens", 0)
        p_in, p_out = price["input"], price["output"]
        p_read = price.get("cache_input", p_in)
        p_write = price.get("cache_write", p_in)
        out["list_usd"] = round((fresh * p_in + read * p_read + written * p_write + output * p_out) / 1e6, 8)
        out["no_cache_usd"] = round(((fresh + read + written) * p_in + output * p_out) / 1e6, 8)
    if balance:
        try:
            out["balance_usd"] = float(balance)
        except ValueError:
            pass
    return out or None


def _venice_max_images(caps: dict) -> int | None:
    """Images per request as Venice lists it: 0 without vision, 1 without
    multi-image support, else maxImages (None when it gives no number)."""
    if not caps.get("supportsVision"):
        return 0
    if not caps.get("supportsMultipleImages"):
        return 1
    n = caps.get("maxImages")
    return n if isinstance(n, int) and n >= 0 else None


_SMALL = re.compile(r"\b(flash|mini|nano|small|lite|luna|haiku|fast|affordable|efficient)\b", re.I)
_OLD = re.compile(r"\b(legacy|older|previous|deprecated)\b", re.I)


def suggest(catalog_models: list[dict]) -> dict:
    """Main/Background picks from the provider's own list: its order (OpenAI
    ranks by priority) and wording ("fast and affordable", "-flash", "legacy").
    Background is "" when the provider lists no clearly smaller model."""
    text = lambda m: f"{m['id']} {m['name']} {m.get('description') or ''}"
    current = [m for m in catalog_models if not _OLD.search(m.get("description") or "")] or catalog_models
    main = next((m for m in current if not _SMALL.search(text(m))), current[0] if current else None)
    small = next((m for m in current if _SMALL.search(text(m)) and m is not main), None)
    return {"big": main["id"] if main else "", "small": small["id"] if small else ""}


def catalog_entry(account: dict, model: str) -> dict | None:
    for m in (account.get("catalog") or {}).get("models", []):
        if m["id"] == model:
            return m
    return None


def resolve_effort(account: dict, model: str, requested: str | None) -> str | None:
    """The reasoning effort to send upstream, or None to send none.

    A fixed per-account setting wins over Claude Code's /effort. A level the
    model does not support is an error, never rounded to a nearby one. With
    no level at all, none is sent and the provider applies its own default.
    """
    fixed = (account.get("options") or {}).get("reasoning_effort")
    want = fixed if fixed and fixed != "auto" else requested
    if not want:
        return None
    entry = catalog_entry(account, model)
    supported = entry["efforts"] if entry else None
    if supported == []:
        if fixed and fixed != "auto":
            raise Unsupported(f"{model} has no reasoning effort setting, but {account['label']} "
                              f"is fixed to {fixed!r}; set Effort to 'Follow Claude Code'")
        return None  # Claude Code always sends a level; this model simply has no knob
    if supported and want not in supported:
        source = "the account's fixed Effort" if want == fixed else "Claude Code (/effort)"
        raise Unsupported(f"{model} does not support effort {want!r} requested by {source}; "
                          f"supported: {', '.join(supported)}")
    return want


def stamp(models: list[dict] | None, error: str | None = None) -> dict:
    return {"fetched_at": time.time(), "models": models or [], "error": error,
            "suggested": suggest(models or [])}
