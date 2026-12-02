"""Headless front end: the same startup as every front end (app_base.py), no UI. For servers, systemd, ssh, CI.

    python app.py --headless

Logs go to the usual log file (and warnings to stderr). It runs until SIGTERM or SIGINT, then stops cleanly: the
clean-up the startup registered (disarm Claude Code's link, stop the local MCP servers, stop the runtime) runs once,
and the process exits 0.
"""

from __future__ import annotations

import logging
import signal
import threading

from app_base import AppBase

logger = logging.getLogger("voitta-desktop")


class HeadlessApp(AppBase):
    terminal_mode = True

    def __init__(self):
        self._init_base()
        self._build_proxy_stack()

    def run(self) -> None:
        """Start everything (raises StartupError if it cannot), then block until SIGTERM or SIGINT."""
        import lifecycle

        stop = threading.Event()

        def on_signal(signum, _frame):
            logger.warning("headless: %s received, stopping", signal.Signals(signum).name)
            stop.set()

        # Installed before the servers start, replacing lifecycle's handlers: those log the signal and then re-raise
        # it with the default disposition, which kills the process before the clean-up could run.
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, on_signal)
        self.start_background_servers()
        print(f"Voitta Desktop running headless: LLM proxy http://127.0.0.1:{self.llm_proxy_port}, "
              f"MCP proxy http://127.0.0.1:{self.mcp_proxy_port}/mcp", flush=True)
        stop.wait()
        lifecycle.run_cleanups("headless stop")
