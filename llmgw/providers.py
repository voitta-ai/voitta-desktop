"""Provider presets.

Every account has a ``kind`` that selects the adapter in ``upstream.py``:

  anthropic_oauth   Claude subscription; pass through, swap auth
  anthropic_compat  Anthropic-shaped API-key endpoint (DeepSeek, Kimi, GLM...)
  openai_chat       OpenAI Chat Completions shape (Mistral, OpenAI API, ...)
  openai_codex      ChatGPT subscription via the Codex Responses backend

``models`` starts empty; the first model listing fills it from the provider's
own catalog (``models.suggest``). It maps Claude Code's two tiers onto the provider's models: requests
for a ``*haiku*`` model use ``small``, every other ``claude-*`` model uses
``big``. A model name that does not start with ``claude`` is sent as-is, so
``/model deepseek-reasoner`` in Claude Code works without remapping.

The services the LLMs page offers are these built-ins, minus any the user
removed, plus services the user added (``Services``, saved beside the
accounts). Code that needs a provider's settings goes through ``preset``.
"""

import json
import os
import re
from pathlib import Path

from .common import Unsupported

PRESETS = {
    "claude": {
        "label": "Claude (subscription)",
        "kind": "anthropic_oauth",
        "base_url": "https://api.anthropic.com",
        "auth": "oauth",
        "models": None,  # native, never remapped
    },
    "openai": {
        "label": "ChatGPT (subscription)",
        "kind": "openai_codex",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "auth": "oauth",
        "models": {"big": "", "small": ""},
    },
    "deepseek": {
        "label": "DeepSeek (API key)",
        "kind": "anthropic_compat",
        "base_url": "https://api.deepseek.com/anthropic",
        "auth": "api_key",
        "models_listing": "openai_root",
        "models": {"big": "", "small": ""},
    },
    "mistral": {
        "label": "Mistral (API key)",
        "kind": "openai_chat",
        "base_url": "https://api.mistral.ai/v1",
        "auth": "api_key",
        "models": {"big": "", "small": ""},
        # Mistral rejects tool_call ids that are not exactly 9 alphanumerics,
        # and rejects unknown request fields such as stream_options.
        "tool_id_style": "alnum9",
        "stream_usage_option": False,
        "prompt_cache_key": True,
    },
    "openai_api": {
        "label": "OpenAI (API key)",
        "kind": "openai_chat",
        "base_url": "https://api.openai.com/v1",
        "auth": "api_key",
        "models": {"big": "", "small": ""},
        "max_tokens_field": "max_completion_tokens",
        "reasoning_param": True,
        "prompt_cache_key": True,
    },
    "venice": {
        "label": "Venice AI (API key)",
        "kind": "openai_chat",
        "base_url": "https://api.venice.ai/api/v1",
        "auth": "api_key",
        "models": {"big": "", "small": ""},
        "max_tokens_field": "max_completion_tokens",  # max_tokens is deprecated there
        "reasoning_param": True,
        # Venice adds its own system prompt unless told not to, and some of its
        # models put <think> blocks into the answer text.
        "extra_body": {"venice_parameters": {"include_venice_system_prompt": False,
                                             "strip_thinking_response": True}},
        # Keeps one conversation on one provider; without it Venice routes by the
        # first user message, which many Claude Code windows share.
        "prompt_cache_key": True,
    },
    "custom_anthropic": {
        "label": "Other Anthropic-compatible (API key)",
        "kind": "anthropic_compat",
        "base_url": "",
        "auth": "api_key",
        "models": {"big": "", "small": ""},
    },
    "custom_openai": {
        "label": "Other OpenAI-compatible (API key)",
        "kind": "openai_chat",
        "base_url": "",
        "auth": "api_key",
        "models": {"big": "", "small": ""},
    },
}

# Adapter options an account inherits from its preset unless it overrides them.
OPTION_KEYS = ("tool_id_style", "stream_usage_option", "max_tokens_field", "reasoning_param", "extra_body",
               "prompt_cache_key")

# The API shapes a service the user adds can have. Subscriptions need their
# own login flow, so they are built-in only.
SERVICE_KINDS = {"openai_chat": "OpenAI-compatible", "anthropic_compat": "Anthropic-compatible"}


class Services:
    """The services the LLMs page offers, and where the user's changes live.

    ``services.json`` holds ``{"custom": {id: preset}, "hidden": [builtin ids]}``.
    Removing a built-in only hides it (it can be restored); a removed custom
    service is gone. A hidden built-in still resolves, so nothing that names
    it breaks.
    """

    def __init__(self):
        self.path: Path | None = None
        self.custom: dict[str, dict] = {}
        self.hidden: set[str] = set()

    def load(self, path: Path):
        self.path = path
        data = json.loads(path.read_text()) if path.exists() else {}
        self.custom = data.get("custom", {})
        self.hidden = set(data.get("hidden", [])) & PRESETS.keys()

    def _save(self):
        if self.path is None:
            raise RuntimeError("services file not loaded")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"custom": self.custom, "hidden": sorted(self.hidden)}, f, indent=2)
        os.replace(tmp, self.path)

    def get(self, provider: str) -> dict | None:
        return PRESETS.get(provider) or self.custom.get(provider)

    def visible(self) -> dict[str, dict]:
        """Built-ins first (in their order), then the user's, in the order added."""
        out = {k: p for k, p in PRESETS.items() if k not in self.hidden}
        out.update(self.custom)
        return out

    def add(self, label: str, kind: str, base_url: str) -> str:
        label, base_url = label.strip(), base_url.strip().rstrip("/")
        if not label:
            raise ValueError("a name is required")
        if kind not in SERVICE_KINDS:
            raise ValueError(f"API type must be one of: {', '.join(SERVICE_KINDS)}")
        if not re.match(r"https?://[^/\s]+", base_url):
            raise ValueError("base URL must start with http:// or https://")
        if any(p["label"].split(" (")[0].lower() == label.lower() for p in self.visible().values()):
            raise ValueError(f"there is already a service named {label!r}")
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32] or "service"
        service_id, n = f"svc-{slug}", 2
        while self.get(service_id):
            service_id, n = f"svc-{slug}-{n}", n + 1
        self.custom[service_id] = {"label": label, "kind": kind, "base_url": base_url, "auth": "api_key",
                                   "models": {"big": "", "small": ""}, "custom": True}
        self._save()
        return service_id

    def remove(self, provider: str):
        if provider in self.custom:
            del self.custom[provider]
        elif provider in PRESETS:
            if PRESETS[provider]["auth"] != "api_key":
                raise ValueError(f"{PRESETS[provider]['label']} is a built-in login and can't be removed")
            self.hidden.add(provider)
        else:
            raise KeyError(provider)
        self._save()

    def restore(self, provider: str):
        if provider not in self.hidden:
            raise KeyError(provider)
        self.hidden.discard(provider)
        self._save()


SERVICES = Services()


def preset(provider: str) -> dict:
    p = SERVICES.get(provider)
    if p is None:
        raise ValueError(f"unknown provider {provider!r}")
    return p


def option(account: dict, key: str, default=None):
    if key in account.get("options", {}):
        return account["options"][key]
    return (SERVICES.get(account["provider"]) or {}).get(key, default)


def map_model(account: dict, requested: str) -> str:
    models = account.get("models")
    if not models or not requested.startswith("claude"):
        return requested
    tier = "small" if "haiku" in requested else "big"
    if not models.get(tier):
        raise Unsupported(f"{account['label']}: no {'Background' if tier == 'small' else 'Main'} model "
                          f"is set (Claude Code asked for {requested}); pick one in Voitta Desktop (Settings → LLMs)")
    return models[tier]
