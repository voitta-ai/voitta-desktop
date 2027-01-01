"""The one startup every front end shares: config, ports, local MCP servers, the proxy stack, the servers.

The macOS menu bar app, the terminal UI and headless mode all start through here, then only draw (or don't):

    AppBase._init_base()          config, ports (a busy port raises StartupError), auth state
    AppBase._build_proxy_stack()  middleware, optimizers, LLM accounts, the LLM proxy
    AppBase.start_background_servers()
                                  local MCP servers, then both proxies on the shared loop; returns once both are
                                  listening, or raises StartupError (never runs half started)

A port is never swapped for another one: Claude Code's settings and MCP entry name it, so a different port would
quietly break every client. A busy port is a startup failure, said once, with the port and what to do about it.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import threading
from pathlib import Path

from config import (
    CONFIG_PATH, apps_for_backend, claude_link_armed, load_config, migrate_from_legacy, save_config,
)
from mcp_lifecycle import MCPLifecycleMixin
from paths import LEGACY_SETTINGS_PATH
from ports import busy_port_message, port_is_free

logger = logging.getLogger("voitta-desktop")

# voitta-auth's own config, which a first run of this app takes over.
LEGACY_AUTH_CONFIG = Path.home() / ".voitta_auth" / "apps.json"

# How long start_background_servers waits for both proxies to listen.
STARTUP_TIMEOUT_S = 30.0


class StartupError(Exception):
    """The app cannot start as configured (a busy port, a proxy that did not come up). Each front end shows it its
    own way and exits with EXIT_STARTUP_FAILED."""


EXIT_STARTUP_FAILED = 2


def _check_ports(llm_port: int, mcp_port: int) -> None:
    """Both proxy ports must be free and different, else StartupError. The bind itself is checked again when the
    servers start (start_background_servers): something may take a port in between."""
    if llm_port == mcp_port:
        raise StartupError(f"llm_proxy.port and mcp_proxy.port are both {llm_port} in {CONFIG_PATH}; they must differ")
    for label, port, setting in (("LLM proxy", llm_port, "llm_proxy.port"), ("MCP proxy", mcp_port, "mcp_proxy.port")):
        if not port_is_free(port):
            raise StartupError(busy_port_message(label, port, f"{setting} in {CONFIG_PATH}"))


def proxy_ports(cfg: dict) -> tuple[int, int]:
    """(LLM proxy port, MCP proxy port) as configured."""
    return int(cfg.get("llm_proxy", {}).get("port", 18900)), int(cfg.get("mcp_proxy", {}).get("port", 18765))


def check_ports_free() -> None:
    """The configured proxy ports are free, else StartupError. app.main() calls this before anything that belongs to
    a running copy is touched (its conversations, its run marker): a busy port usually means another copy runs."""
    _check_ports(*proxy_ports(load_config()))


class AppBase(MCPLifecycleMixin):
    """Shared state and lifecycle for every Voitta Desktop front end.

    Front ends implement:
        notify_update()  — called from the runtime thread when conversation state changes
    """

    # True for the terminal UI and headless mode: no AppKit, no windows.
    terminal_mode: bool = False

    def _load_config_only(self) -> None:
        """apps.json and the settings read from it: the ports, the upstream, the MCP servers, the link intent.
        Starts and checks nothing (``--configure-claude`` uses just this, while the app may hold the ports)."""
        self.first_run = not CONFIG_PATH.exists()
        self._config = self._load_or_migrate_config()
        llm_proxy_cfg = self._config.get("llm_proxy", {})
        self.mcp_servers: list[dict] = list(self._config.get("mcp_servers", []))
        self.llm_proxy_port, self.mcp_proxy_port = proxy_ports(self._config)
        self.llm_upstream_url: str = llm_proxy_cfg.get("upstream_url", "https://api.anthropic.com")
        self.claude_link_armed: bool = claude_link_armed(self._config)

    def _init_base(self) -> None:
        """Config, ports and auth state. Raises StartupError if a configured port is busy."""
        self._auth_lock = threading.Lock()
        self._auth: dict = {}
        self._load_config_only()
        self._check_ports()

        for app in self._config.get("apps", []):
            for backend in app.get("use_for", []):
                self._auth[(app["id"], backend)] = {
                    "token": None, "refresh_token": None, "profile": None, "refresh_timer": None, "msal_app": None,
                }

        self.disabled_tools: set[str] = set(self._config.get("disabled_tools", []))
        tools_cfg = self._config.get("tools", {})
        self.suppress_codex_popup: bool = bool(tools_cfg.get("suppress_codex_popup", True))
        self.suppress_claude_popup: bool = bool(tools_cfg.get("suppress_claude_popup", False))

        self._mcp_tools: dict[str, list[str]] = {}
        self._mcp_upstream_instructions: dict[str, str] = {}
        self._mcp_backends: list = []
        self._active_app: dict = {}
        self._init_active_defaults()

    # ── Config ───────────────────────────────────────────────────────

    def _load_or_migrate_config(self) -> dict:
        """apps.json, or on a first run one made from the voitta-auth settings this app replaced."""
        if CONFIG_PATH.exists():
            return load_config()
        if LEGACY_AUTH_CONFIG.exists():
            try:
                data = json.loads(LEGACY_AUTH_CONFIG.read_text())
            except (OSError, ValueError) as e:
                logger.warning("ignoring unreadable %s: %s", LEGACY_AUTH_CONFIG, e)
            else:
                if "proxy" in data and "mcp_proxy" not in data:
                    data["mcp_proxy"] = data.pop("proxy")
                data.setdefault("llm_proxy", {"port": 18900})
                data["llm_proxy"].setdefault("upstream_url", "https://api.anthropic.com")
                save_config(data)
                return load_config()
        legacy = {}
        if LEGACY_SETTINGS_PATH.exists():
            try:
                legacy = json.loads(LEGACY_SETTINGS_PATH.read_text())
            except (OSError, ValueError) as e:
                logger.warning("ignoring unreadable %s: %s", LEGACY_SETTINGS_PATH, e)
        save_config(migrate_from_legacy(legacy))
        return load_config()

    def _save_config(self) -> None:
        save_config(self._config)

    def _app_by_id(self, app_id):
        return next((a for a in self._config.get("apps", []) if a["id"] == app_id), None)

    def _init_active_defaults(self):
        for backend in ("rag", "google_workspace"):
            for app in apps_for_backend(self._config, backend):
                key = (backend, app["type"])
                if key not in self._active_app:
                    self._active_app[key] = app["id"]

    # ── Ports ────────────────────────────────────────────────────────

    def _check_ports(self) -> None:
        _check_ports(self.llm_proxy_port, self.mcp_proxy_port)

    # ── Live UI hook — front ends override ───────────────────────────

    def notify_update(self) -> None:
        """Called from the runtime thread when conversation state changes."""

    # ── The proxy stack — identical for every front end ──────────────

    def _build_proxy_stack(self):
        """Middleware, optimizers, LLM accounts and the LLM proxy, stored on self."""
        from middleware import ConversationTracker, RequestLogger
        from middleware.cache_sim import CacheSimulator
        from optimizers import OptimizerPipeline, configure_tool_window
        from optimizers.bash_compress import BashCompressor
        from optimizers.cache_lifetime import CacheLifetime
        from optimizers.keep_warm import KeepWarm
        from optimizers.image import ImageOptimizer
        from optimizers.thinking import ThinkingOptimizer
        from optimizers.tool_result import ToolResultOptimizer
        from optimizers.tool_use import ToolUseOptimizer
        from proxy import AnthropicProxy
        from llmgw.web import LlmAccounts

        time_cfg = self._config.get("time", {})
        bash_cfg = self._config.get("bash", {})
        opt_cfg = self._config.get("optimizer", {})

        self._tracker = ConversationTracker()
        self._tracker.app_ref = self  # for notify_update callbacks
        self._request_logger = RequestLogger()
        self._tool_result_optimizer = ToolResultOptimizer(
            keep_turns=int(time_cfg.get("tool_result_keep_turns", 5))
        )
        self._image_optimizer = ImageOptimizer(
            keep_turns=int(time_cfg.get("image_keep_turns", 5))
        )
        self._thinking_optimizer = ThinkingOptimizer(
            keep_turns=int(time_cfg.get("thinking_keep_turns", 5))
        )
        self._bash_compressor = BashCompressor(
            strip_ansi=bool(bash_cfg.get("strip_ansi", True)),
            trim_whitespace=bool(bash_cfg.get("trim_whitespace", True)),
            strip_progress=bool(bash_cfg.get("strip_progress", False)),
            smart_commands=bool(bash_cfg.get("smart_commands", False)),
        )
        self._tool_use_optimizer = ToolUseOptimizer(
            keep_turns=int(time_cfg.get("tool_result_keep_turns", 5)),
            min_chars=int(bash_cfg.get("tool_use_ref_min_chars", 500)),
        )
        # BashCompressor runs first so other Bash-handling optimizers see
        # already-compressed output (no double accounting).
        self._optimizer_pipeline = OptimizerPipeline(
            [
                self._bash_compressor,
                self._tool_use_optimizer,
                self._tool_result_optimizer,
                self._image_optimizer,
                self._thinking_optimizer,
            ],
            enabled=bool(opt_cfg.get("enabled", False)),
            haiku_only=bool(opt_cfg.get("haiku_only", False)),
            tracker=self._tracker,
        )
        configure_tool_window(self._optimizer_pipeline.optimizers, time_cfg)
        self._cache_lifetime = CacheLifetime(self._tracker, enabled=bool(opt_cfg.get("short_cache", False)))
        self._keep_warm = KeepWarm(self._tracker, enabled=bool(opt_cfg.get("keep_warm", False)))
        self._cache_sim = CacheSimulator(tracker=self._tracker)
        # What the optimizer does to the bill, measured from billed usage.
        # Prices are read once from Anthropic's pricing page, in the background;
        # the ledger never blocks a request, and the app runs without it if it
        # can't open its database.
        from pricing.prices import PRICES
        from savings import Ledger
        PRICES.load_in_background()
        try:
            self._ledger = Ledger(PRICES)
        except Exception:
            logging.getLogger("voitta-desktop.savings").exception("savings ledger unavailable")
            self._ledger = None
        self._tracker.ledger = self._ledger
        if self._ledger is not None:
            self._keep_warm.on_ping = self._ledger.reread
        # LLM accounts: which upstream each Claude Code window's requests go
        # to, after the middleware above. "As is" (the default) changes nothing.
        self._llm = LlmAccounts(port=self.llm_proxy_port)
        self._tracker.on_context = self._llm.record_context
        self._llm.tool_gate = lambda: getattr(self, "_tool_gate", None)  # /mcp per-window tools
        self._llm.mcp_url = f"http://127.0.0.1:{self.mcp_proxy_port}/mcp"
        self._proxy = AnthropicProxy(
            middlewares=[
                self._request_logger,
                self._tracker,
                self._optimizer_pipeline,
                self._cache_lifetime,
                self._cache_sim,
                self._keep_warm,
            ],
            port=self.llm_proxy_port,
            upstream_url=self.llm_upstream_url,
            llm=self._llm,
        )
        self._keep_warm.upstream = lambda: self._proxy.upstream_url
        self._keep_warm.is_as_is = self._llm.is_as_is
        self._proxy_running = False

    # ── Background servers ───────────────────────────────────────────────
    #
    # Both proxies, and the request-logger watchdog, are coroutines on the
    # one shared loop (runtime.py).

    def start_background_servers(self) -> None:
        """Start the local MCP servers, then both proxies, and return once both proxies listen.

        Raises StartupError when either proxy cannot start (its port was taken since _check_ports, or it failed),
        after stopping whatever did start: the app never runs with one proxy missing. Also re-arms Claude Code's link
        if the person had it on, and registers the clean-up that disarms it and stops the local servers on quit.
        """
        import lifecycle
        from runtime import runtime

        runtime.start()
        # Not atexit alone: AppKit's terminate: skips it. See
        # lifecycle.install_appkit_termination_observer().
        lifecycle.register_cleanup(runtime.shutdown, "runtime.shutdown")
        self._sync_edit_mcp_env()
        self._sync_jira_mcp_env()
        self._start_mcp_subprocesses()

        # Each proxy resolves its future once it listens; a proxy that fails to start fails its future instead.
        llm_up, mcp_up = concurrent.futures.Future(), concurrent.futures.Future()
        runtime.spawn(self._serve_llm_proxy(llm_up), name="llm-proxy")
        runtime.spawn(self._serve_mcp_proxy(mcp_up), name="mcp-proxy")
        try:
            for label, up in (("LLM proxy", llm_up), ("MCP proxy", mcp_up)):
                try:
                    up.result(timeout=STARTUP_TIMEOUT_S)
                except concurrent.futures.TimeoutError:
                    raise StartupError(f"{label} did not start listening within {STARTUP_TIMEOUT_S:.0f} s") from None
        except BaseException:
            runtime.shutdown()
            self._stop_mcp_subprocesses()
            raise
        runtime.spawn(self._request_logger._watch_pending(), name="request-watchdog")
        runtime.spawn(self._keep_warm.run(), name="keep-warm")

        self._rearm_claude_link_if_intended()
        lifecycle.register_cleanup(self._disarm_claude_link_on_quit, "disarm_claude_link")

    async def _serve_llm_proxy(self, up: concurrent.futures.Future) -> None:
        try:
            await self._proxy.start()
        except OSError as e:
            up.set_exception(StartupError(
                busy_port_message("LLM proxy", self.llm_proxy_port, f"llm_proxy.port in {CONFIG_PATH}")
                if not port_is_free(self.llm_proxy_port) else f"LLM proxy could not start: {e}"))
            return
        except Exception as e:
            up.set_exception(StartupError(f"LLM proxy could not start: {type(e).__name__}: {e}"))
            raise
        self._proxy_running = True
        logger.info("LLM proxy started on port %d", self.llm_proxy_port)
        up.set_result(None)

    async def _serve_mcp_proxy(self, up: concurrent.futures.Future) -> None:
        from mcpproxy.server import serve_mcp_proxy

        def listening(error: str | None) -> None:
            if up.done():
                return
            if error is None:
                up.set_result(None)
            else:
                up.set_exception(StartupError(
                    busy_port_message("MCP proxy", self.mcp_proxy_port, f"mcp_proxy.port in {CONFIG_PATH}")
                    if not port_is_free(self.mcp_proxy_port) else f"MCP proxy could not start: {error}"))

        try:
            await serve_mcp_proxy(self, self.mcp_proxy_port, on_started=listening)
        except Exception as e:
            listening(f"{type(e).__name__}: {e}")
            raise
