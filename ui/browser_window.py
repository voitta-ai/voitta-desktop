"""The Voitta Browser… window: the state of Voitta Browser on this Mac, Install and Remove.

All decisions are in mcpproxy/browser_setup.py (tested without AppKit); this module only draws the page and passes
the buttons to it. Install and Remove change Settings' MCP Servers list through _apply_settings, so the restart prompt
for a changed list is the usual one.
"""
from __future__ import annotations

import copy
import json
import logging
import subprocess
from pathlib import Path

import objc
from AppKit import NSApp, NSBackingStoreBuffered, NSPasteboard, NSPasteboardTypeString, NSWindow
from Foundation import NSMakeRect, NSNotificationCenter, NSObject
from WebKit import WKWebView, WKWebViewConfiguration, WKWebsiteDataStore

from mcpproxy import browser, browser_setup
from runtime import runtime
from ui.chart import _safe_json
from ui.main_thread import on_main_thread

logger = logging.getLogger("voitta-desktop.browser_window")

_PAGE = Path(__file__).with_name("browser_window.html")


@on_main_thread
def _js(app_ref, js: str):
    refs = getattr(app_ref, "_browser_window_refs", None)
    if refs:
        refs[1].evaluateJavaScript_completionHandler_(js, None)


class _Bridge(NSObject):
    """WKScriptMessageHandler for the page's buttons, and the window-close observer."""

    def initWithApp_(self, app_ref):
        self = objc.super(_Bridge, self).init()
        if self is not None:
            self._app = app_ref
        return self

    def userContentController_didReceiveScriptMessage_(self, _ucc, message):
        method = json.loads(str(message.body()))["method"]
        app_ref = self._app
        if method == "copy":
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(str(browser_setup.state(browser.this_app(), app_ref.mcp_servers).folder),
                                  NSPasteboardTypeString)
            return
        if method == "extensions":
            subprocess.run(["open", "-a", "Google Chrome", "chrome://extensions"], check=False)
            return
        runtime.run_blocking(lambda: app_ref._browser_window_do(method))

    def windowWillClose_(self, _notification):
        NSNotificationCenter.defaultCenter().removeObserver_(self)
        refs = getattr(self._app, "_browser_window_refs", None)
        if refs is not None:
            refs[1].configuration().userContentController().removeScriptMessageHandlerForName_("voittaBrowser")
            self._app._browser_window_refs = None
        self._app._demote_after_keyboard()


class BrowserWindowMixin:
    """Mixin for the menu app: Voitta Browser… and what its buttons do."""

    def show_browser_window(self, _sender=None):
        refs = getattr(self, "_browser_window_refs", None)
        if refs and refs[0].isVisible():
            NSApp.activateIgnoringOtherApps_(True)
            refs[0].makeKeyAndOrderFront_(None)
            self._browser_window_do("state")
            return
        window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 640, 420), 1 | 2 | 8, NSBackingStoreBuffered, False)   # titled, closable, resizable
        window.setTitle_("Voitta Browser")
        window.setReleasedWhenClosed_(False)
        window.center()
        bridge = _Bridge.alloc().initWithApp_(self)
        cfg = WKWebViewConfiguration.alloc().init()
        cfg.setWebsiteDataStore_(WKWebsiteDataStore.nonPersistentDataStore())
        cfg.userContentController().addScriptMessageHandler_name_(bridge, "voittaBrowser")
        webview = WKWebView.alloc().initWithFrame_configuration_(window.contentView().bounds(), cfg)
        webview.setAutoresizingMask_(18)
        window.contentView().addSubview_(webview)
        st = browser_setup.state(browser.this_app(), self.mcp_servers).to_json()
        page = _PAGE.read_text(encoding="utf-8").replace("/*INITIAL*/", f"window._show({_safe_json(st)});")
        webview.loadHTMLString_baseURL_(page, None)
        NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            bridge, "windowWillClose:", "NSWindowWillCloseNotification", window)
        self._browser_window_refs = (window, webview, bridge)
        self._promote_for_keyboard()
        NSApp.activateIgnoringOtherApps_(True)
        window.makeKeyAndOrderFront_(None)

    def _browser_window_do(self, method: str):
        """A button, off the main thread. Errors are shown in the window, never swallowed."""
        app = browser.this_app()
        try:
            if method == "install":
                if app is None:
                    raise RuntimeError(browser.setup_problem(None))
                servers, done = browser_setup.install(app, self.mcp_servers)
                self._browser_window_save(servers)
                _js(self, f"window._done({_safe_json(done)})")
            elif method == "remove":
                servers, done = browser_setup.remove(self.mcp_servers)
                self._browser_window_save(servers)
                _js(self, f"window._done({_safe_json(done)})")
            elif method != "state":
                raise ValueError(f"unknown action {method!r}")
        except Exception as exc:
            logger.exception("voitta browser window: %s failed", method)
            _js(self, f"window._error({_safe_json(f'{method} failed: {exc}')})")
        _js(self, f"window._show({_safe_json(browser_setup.state(app, self.mcp_servers).to_json())})")

    def _browser_window_save(self, servers: list[dict]):
        if servers == self.mcp_servers:
            return
        cfg = copy.deepcopy(self._config)
        cfg["mcp_servers"] = servers
        self._apply_settings(cfg)
