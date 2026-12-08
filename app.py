#!/usr/bin/env python3
"""Voitta Desktop — LLM proxy and MCP proxy for Claude Code, with a front end per platform.

    python app.py                     macOS: menu bar app       Linux: terminal UI
    python app.py --terminal          terminal UI (any OS)
    python app.py --headless          no UI, runs until SIGTERM (any OS)
    python app.py --configure-claude  configure Claude Code to use this app, then exit (any OS)

Every front end starts through app_base.AppBase. When it cannot start (a busy port, a proxy that does not come up)
the process says why and exits with app_base.EXIT_STARTUP_FAILED (2); it never runs half started.

Two callers:
  • From source:  `python app.py`                  — runs main() under __name__
  • Briefcase:    `src/voitta_desktop/__main__.py` imports main()
"""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import paths


def _wire_ca_bundle() -> None:
    """Point Python's SSL machinery at certifi's CA bundle.

    Briefcase's standalone Python (what ships inside the .app) has no
    /etc/ssl/cert.pem and no SSL_CERT_FILE in its env, so aiohttp's TLS
    handshake to api.anthropic.com fails with
    "unable to get local issuer certificate". On terminal dev the system
    Python or venv certifi resolves this implicitly; in the bundle we must
    do it ourselves. Setting SSL_CERT_FILE / SSL_CERT_DIR before any
    aiohttp / ssl import is the simplest fix that requires no proxy-side
    change. Harmless when the vars are already set or on systems where
    Python found a bundle on its own.
    """
    import os
    try:
        import certifi
    except ImportError:
        return  # CLI dev without certifi installed — let system Python handle it
    bundle = certifi.where()
    os.environ.setdefault("SSL_CERT_FILE", bundle)
    os.environ.setdefault("SSL_CERT_DIR", os.path.dirname(bundle))
    # requests / urllib3 use their own env var
    os.environ.setdefault("REQUESTS_CA_BUNDLE", bundle)


def _parse_args():
    import argparse
    p = argparse.ArgumentParser(description="Voitta Desktop")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--terminal", action="store_true",
                      help="Run the terminal UI (the default on Linux; on macOS instead of the menu bar app).")
    mode.add_argument("--headless", action="store_true",
                      help="Run with no UI until SIGTERM or SIGINT (servers, systemd, ssh).")
    mode.add_argument("--configure-claude", action="store_true",
                      help="Configure Claude Code to use this app (LLM proxy, MCP entry, /llm mod), then exit.")
    return p.parse_args()


def _configure_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.WARNING, format="[%(name)s] %(levelname)s: %(message)s")
    file_handler = RotatingFileHandler(log_dir / "desktop.log", maxBytes=5_000_000, backupCount=3)
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s"))
    logging.getLogger().addHandler(file_handler)
    logging.getLogger("fastmcp.server.providers.aggregate").setLevel(logging.DEBUG)
    logging.getLogger("voitta-desktop.tracker").setLevel(logging.DEBUG)
    logging.getLogger("voitta-desktop.proxy").setLevel(logging.DEBUG)
    # Root sits at WARNING, so these would otherwise drop their INFO lines —
    # including "clean exit", which is exactly what distinguishes a normal
    # quit from a silent kill when reading back a crash.
    logging.getLogger("voitta-desktop.lifecycle").setLevel(logging.DEBUG)
    logging.getLogger("voitta-desktop.runtime").setLevel(logging.DEBUG)
    logging.getLogger("voitta-desktop.object_store").setLevel(logging.INFO)
    logging.getLogger("voitta-desktop.paths").setLevel(logging.INFO)
    # The gate's own decisions were invisible at WARNING: an OK that disabled
    # nothing, a JS failure that fell back to disabling nothing, and a silent
    # Cancel were indistinguishable in the log — while all three lead to very
    # different tool exposure.
    logging.getLogger("voitta-desktop.tool_gate").setLevel(logging.INFO)
    # What each optimizer changed and cache-breakpoint placement are logged
    # at INFO and were silently dropped by the WARNING root — the only view of
    # what went upstream, since the request logger records the *inbound* body.
    logging.getLogger("voitta-desktop.optimizers").setLevel(logging.INFO)
    # The savings ledger and the price table: where prices came from, and any
    # request it could not record.
    logging.getLogger("voitta-desktop.savings").setLevel(logging.INFO)
    logging.getLogger("voitta-desktop.pricing").setLevel(logging.INFO)
    # Silence MCP SDK post-cancellation SSE spam.
    logging.getLogger("mcp.client.streamable_http").setLevel(logging.CRITICAL)
    # The MCP server's own story, which the WARNING root dropped: backends at
    # start, sessions opening and closing, health changes and rebuilds
    # (mcpproxy/health.py), and the session manager starting, shutting down
    # (the 2026-10-13 outage began with exactly that line) or a session going
    # idle. uvicorn's errors reach this file at all only because health.py
    # runs it without its stderr logging config.
    logging.getLogger("voitta-desktop.mcp").setLevel(logging.INFO)
    logging.getLogger("mcp.server.streamable_http_manager").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)


def _mode(args) -> str:
    import platform
    if args.headless:
        return "headless"
    if args.configure_claude:
        return "configure-claude"
    if args.terminal or platform.system() != "Darwin":
        return "terminal"
    return "menu"


def _configure_claude() -> int:
    """--configure-claude: write Claude Code's config for this app's ports, print each step, exit 0 if all worked."""
    import asyncio

    import claude_setup
    from app_base import AppBase
    from llmgw.web import LlmAccounts

    class _Config(AppBase):
        """Config and ports as the app would use them; nothing is started (the ports may be in use by the app)."""
        def __init__(self):
            self._load_config_only()
            self._llm = LlmAccounts(port=self.llm_proxy_port)
            self._llm.mcp_url = f"http://127.0.0.1:{self.mcp_proxy_port}/mcp"

    app = _Config()
    steps = asyncio.run(claude_setup.configure(app))
    for step in steps:
        print(f"{'ok  ' if step.ok else 'FAIL'}  {step.step}: {step.detail}")
    return 0 if all(s.ok for s in steps) else 1


def main() -> None:
    """Configure logging, load .env (if present), and start the chosen front end."""
    import sys

    _wire_ca_bundle()

    args = _parse_args()
    mode = _mode(args)

    from dotenv import load_dotenv
    load_dotenv()

    # Unify the on-disk tree before anything reads config or writes a log.
    paths.migrate_legacy_dirs()
    _configure_logging(paths.LOG_DIR)

    if mode == "configure-claude":
        sys.exit(_configure_claude())

    from app_base import EXIT_STARTUP_FAILED, StartupError, check_ports_free

    def startup_failed(e: StartupError):
        logging.getLogger("voitta-desktop").error("startup failed: %s", e)
        if mode == "menu":
            from ui._native import show_startup_failure
            show_startup_failure(str(e))
        else:
            print(f"Voitta Desktop could not start: {e}", file=sys.stderr)
        sys.exit(EXIT_STARTUP_FAILED)

    # A busy port usually means another copy is running. Checked before this
    # copy touches anything that copy owns: its conversations, its run marker.
    try:
        check_ports_free()
    except StartupError as e:
        startup_failed(e)

    # Previous runs' conversations do not carry over. Must precede any
    # import that opens the object store.
    paths.purge_conversations()

    # Install crash diagnostics immediately after logging is up, so an early
    # failure still gets recorded. See lifecycle.py for why both a signal
    # handler and an on-disk marker are needed.
    import lifecycle
    lifecycle.install()

    try:
        if mode == "menu":
            from ui.menu import VoittaDesktopApp
            app = VoittaDesktopApp()
        elif mode == "terminal":
            from ui.tui.app import TUIApp
            app = TUIApp()
        else:
            from headless import HeadlessApp
            app = HeadlessApp()
        app.run()
    except StartupError as e:
        startup_failed(e)


if __name__ == "__main__":
    main()
