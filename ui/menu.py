"""Voitta Desktop — unified macOS menu bar app.

Auth section on top, conversations below. Dog icon in the menu bar.
Two background servers: LLM proxy (aiohttp) and MCP proxy (FastMCP).
"""
# Main UI module: manages menu bar interactions and background server lifecycle

import logging
import os

import rumps
from AppKit import (
    NSApp,
    NSApplicationActivationPolicyAccessory,
    NSApplicationActivationPolicyRegular,
    NSAttributedString, NSColor, NSEvent, NSEventMaskKeyDown, NSEventModifierFlagCommand,
    NSEventModifierFlagShift, NSFont, NSFontAttributeName,
    NSBaselineOffsetAttributeName,
    NSForegroundColorAttributeName, NSImage, NSMutableAttributedString,
    NSSize, NSTextAttachment, NSTextAttachmentCell,
)
from app_base import AppBase
from config import save_config
from ui._native import _show_modal
from ui.auth_flows import AuthFlowsMixin
from ui.menu_builder import MenuBuilderMixin
from mcpproxy.health import describe
from ui.mcp_health_badge import style_alert_item, style_status_button
from ui.session_explorer import SessionExplorerMixin
from ui.actions import ActionsMixin
from ui.settings_window import SettingsWindowMixin
from ui.stored_conversations import StoredConversationsMixin

logger = logging.getLogger("voitta-desktop")

ICON_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "images", "icon_menubar_bright.png")



# ── Main App ─────────────────────────────────────────────────────────────────

class VoittaDesktopApp(
    AuthFlowsMixin, SessionExplorerMixin, MenuBuilderMixin,
    SettingsWindowMixin, StoredConversationsMixin, ActionsMixin, rumps.App, AppBase,
):
    """The macOS menu bar front end.

    Starts through AppBase like every front end (config, ports, local MCP
    servers, the proxy stack); what is here is drawing the menu and windows.
    AppBase comes last so the front end's own notify_update wins the MRO.
    """
    def __init__(self):
        super().__init__("VoittaDesktop", title=None, quit_button=None)
        self._noop = lambda _: None
        # Config, ports, auth state and the proxy stack: the one startup every
        # front end shares (app_base.py). A busy port raises StartupError,
        # which main() shows as an alert before quitting.
        self._init_base()
        for app in self._config.get("apps", []):
            if app["type"] == "microsoft":
                self._rebuild_msal_for_app(app)
        self._build_proxy_stack()

        # Build menu
        self._menu_items = {}
        self._build_menu()
        # The LLM submenu follows account changes made anywhere (the page, /llm, here).
        self._llm.store.listeners.append(self._fill_llm_menu)
        self._update_auth_state()
        self._install_edit_shortcuts()

        # Local MCP servers, then both proxies (returns once both listen, or
        # raises StartupError), then the Claude link re-armed if it was on.
        self.start_background_servers()

        # Sign-ins survive a restart: reload stored refresh tokens and let
        # each app come back online without a browser round-trip. Needs the
        # runtime up, since each refresh is scheduled on it.
        self.restore_refresh_tokens()

        # The clean-up start_background_servers registered (disarm the Claude
        # link, stop the local servers, stop the runtime) must run on quit.
        # AppKit's terminate: ends the process with a C exit() that never runs
        # Python's atexit, so the termination notification is observed instead.
        import lifecycle
        lifecycle.install_appkit_termination_observer()
        self._install_entry_points(self.first_run)

    def _install_entry_points(self, first_run: bool) -> None:
        """Give the user a way in that does not depend on the status item.

        macOS silently skips status items that do not fit: on a notched
        MacBook with a busy menu bar the dog is never drawn, and with no Dock
        icon and no window the app is then unreachable. So Settings opens on
        first launch, and whenever the app is launched again while running
        (Finder, Spotlight, ``open -a``), which AppKit delivers as a reopen.

        The reopen hook is AppKit's delegate method, added to rumps' delegate
        class before run() sets the delegate, since AppKit may cache which
        optional delegate methods exist at that point.
        """
        import objc
        import rumps.rumps as rumps_impl
        from PyObjCTools import AppHelper

        app = self

        def reopen(_delegate, _sender, _has_visible_windows):
            app.show_settings(None)
            let_appkit_handle = False  # nothing for its default to reopen
            return let_appkit_handle

        objc.classAddMethods(rumps_impl.NSApp, [objc.selector(
            reopen,
            selector=b"applicationShouldHandleReopen:hasVisibleWindows:",
            signature=b"Z@:@Z",
        )])
        if first_run:
            AppHelper.callAfter(self.show_settings, None)

    def _promote_for_keyboard(self):
        """Promote app to a Regular activation policy so popup windows can
        actually take keyboard focus.

        LSUIElement / Accessory apps cannot reliably steal key-window status
        from another foreground app — clicks register on our windows but
        keystrokes stay with whatever app is "active". Promoting to Regular
        for the lifetime of an interactive popup fixes this. Refcounted so
        nested popups don't demote prematurely.
        """
        if not hasattr(self, "_kbd_promotions"):
            self._kbd_promotions = 0
        self._kbd_promotions += 1
        if self._kbd_promotions == 1:
            NSApp.setActivationPolicy_(NSApplicationActivationPolicyRegular)

    def _demote_after_keyboard(self):
        """Counterpart to _promote_for_keyboard — restore Accessory on last close."""
        if not hasattr(self, "_kbd_promotions") or self._kbd_promotions <= 0:
            return
        self._kbd_promotions -= 1
        if self._kbd_promotions == 0:
            NSApp.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    def _install_edit_shortcuts(self):
        """Wire Cmd+C/V/X/A/Z to the focused control via a local event monitor.

        Why: this is an LSUIElement (menu-bar) app with no application menu,
        so the standard editing shortcuts have no menu items to route through
        and silently fail in WKWebView text fields. Installing a main menu
        works for shortcuts but disturbs window activation/key-window behavior
        in a rumps app. A local event monitor avoids touching the main menu —
        it dispatches the relevant selectors through the responder chain via
        NSApp.sendAction_to_from_(sel, None, None) (target=None means "first
        responder"), which WKWebView text fields handle natively.
        """
        SHORTCUTS = {
            "c": "copy:",
            "v": "paste:",
            "x": "cut:",
            "a": "selectAll:",
            "z": "undo:",
        }

        def handler(event):
            flags = event.modifierFlags()
            if not (flags & NSEventModifierFlagCommand):
                return event
            chars = event.charactersIgnoringModifiers() or ""
            chars = chars.lower()
            if chars == "z" and (flags & NSEventModifierFlagShift):
                sel = "redo:"
            else:
                sel = SHORTCUTS.get(chars)
            if sel is None:
                return event
            if NSApp.sendAction_to_from_(sel, None, None):
                return None  # consumed
            return event

        self._edit_event_monitor = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            NSEventMaskKeyDown, handler
        )

    # ── Config ───────────────────────────────────────────────────────────────

    def _set_active(self, backend, app_id):
        app = self._app_by_id(app_id)
        if not app:
            return
        self._active_app[(backend, app["type"])] = app_id
        self._update_auth_state()

    def _is_active(self, backend, app_id):
        app = self._app_by_id(app_id)
        if not app:
            return False
        return self._active_app.get((backend, app["type"])) == app_id

    # Background servers live in AppBase.start_background_servers(); this
    # class no longer owns loops or threads of its own.

    def notify_update(self) -> None:
        """A proxied response just completed (runtime thread). The menu still
        refreshes on its 2-second timer; the Session Explorer window, when
        open, gets an event push so it updates without polling Python."""
        try:
            self._explorer_ping()
        except Exception:
            pass

    # ── Menu bar title + icon ────────────────────────────────────────────────

    @rumps.timer(0.1)
    def _startup_title(self, timer):
        self._update_title()
        timer.stop()

    @rumps.timer(2)
    def _refresh_menu(self, _timer):
        self._update_title()
        self._update_conv_count()

    def _update_title(self):
        try:
            button = self._nsapp.nsstatusitem.button()
        except AttributeError:
            return

        # No separate image — we embed the dog inline via NSTextAttachment
        button.setImage_(None)

        is_dark = "Dark" in str(button.effectiveAppearance().name())
        base = 1.0 if is_dark else 0.0
        font = NSFont.menuBarFontOfSize_(0)

        convs = self._tracker.get_conversations_sorted()
        num_convs = sum(
            1 for c in convs
            if c.turns and not c.parent_id and not c.id.startswith("anon-")
        )
        alpha = 1.0 if self._proxy_running else 0.4

        # Minimal footprint: conversation count + dog only. Savings and the
        # M/G/J auth letters live in the menu itself — menu bar space is
        # scarce. (Auth status is still visible via the dropdown.)
        title = NSMutableAttributedString.alloc().init()

        if num_convs > 0:
            color = NSColor.colorWithCalibratedWhite_alpha_(base, alpha)
            title.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_(
                    f"{num_convs} ", {NSForegroundColorAttributeName: color, NSFontAttributeName: font}
                ))

        # ── Dog icon (inline) ────────────────────────────────────────────────

        icon = NSImage.alloc().initWithContentsOfFile_(ICON_PATH)
        if icon:
            icon_size = 16
            icon.setSize_(NSSize(icon_size, icon_size))
            icon.setTemplate_(False)
            attachment = NSTextAttachment.alloc().init()
            cell = NSTextAttachmentCell.alloc().initImageCell_(icon)
            attachment.setAttachmentCell_(cell)
            icon_str = NSMutableAttributedString.alloc().initWithAttributedString_(
                NSAttributedString.attributedStringWithAttachment_(attachment)
            )
            # Shift the icon down so it aligns with the text midline
            baseline_offset = (font.capHeight() - icon_size) / 2.0
            icon_str.addAttribute_value_range_(
                NSBaselineOffsetAttributeName, baseline_offset, (0, icon_str.length())
            )
            title.appendAttributedString_(icon_str)

        button.setAttributedTitle_(title)
        self._show_mcp_health(button)

    def _show_mcp_health(self, button):
        health = getattr(self, "_mcp_health", None)
        tooltip, line, broken = describe(health.snapshot() if health is not None else None)
        style_status_button(button, broken, tooltip)
        item = getattr(self, "_mcp_alert_item", None)
        if item is not None:
            style_alert_item(item._menuitem, line, broken)

    def _reveal_desktop_log(self, _sender=None):
        from AppKit import NSWorkspace
        from Foundation import NSURL
        from paths import LOG_DIR
        NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
            [NSURL.fileURLWithPath_(str(LOG_DIR / "desktop.log"))])

    # ── About ────────────────────────────────────────────────────────────────

    def show_about(self, _):
        try:
            from voitta_desktop._version import __version__
        except ImportError:
            __version__ = "dev"
        from AppKit import NSAlert
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Voitta Desktop")
        mcp_lines = []
        for s in self.mcp_servers:
            name = s.get("name") or s.get("prefix", "?")
            kind = s.get("kind", "http")
            if kind == "subprocess":
                sp = s.get("subprocess") or {}
                tpl = sp.get("template", "")
                if tpl == "npx":
                    mcp_lines.append(f"  {name}  stdio:npx {sp.get('package', '?')}")
                elif tpl == "command":
                    cmd = " ".join(str(c) for c in (sp.get("command") or [])[:2])
                    mcp_lines.append(f"  {name}  stdio:{cmd}")
                else:
                    mcp_lines.append(f"  {name}  http://127.0.0.1:{sp.get('port', '?')}/mcp")
            else:
                mcp_lines.append(f"  {name}  {s.get('url', '')}")
        alert.setInformativeText_(
            f"Version {__version__}\n\n"
            f"MCP proxy:  http://127.0.0.1:{self.mcp_proxy_port}/mcp\n"
            f"LLM proxy:  http://127.0.0.1:{self.llm_proxy_port}\n\n"
            "Connected MCP servers:\n"
            + ("\n".join(mcp_lines) if mcp_lines else "  (none)")
        )
        alert.addButtonWithTitle_("OK")
        _show_modal(alert)

    # ── Help ─────────────────────────────────────────────────────────────────

    def show_help(self, _):
        from AppKit import NSAlert
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Voitta Desktop Help")
        # Enumerate the configured MCPs straight from self.mcp_servers so the
        # help text reflects what's actually mounted.
        mcp_lines = []
        for s in self.mcp_servers:
            name = s.get("name") or s.get("prefix", "?")
            if s.get("kind") == "subprocess":
                port = (s.get("subprocess") or {}).get("port", "?")
                mcp_lines.append(f"  {name} \u2192 http://127.0.0.1:{port}/mcp")
            else:
                mcp_lines.append(f"  {name} \u2192 {s.get('url', '')}")
        alert.setInformativeText_(
            "Voitta Desktop sits in your menu bar.\n\n"
            "Auth section: click providers to connect/disconnect.\n"
            "Conversations: click '<N> conversations' to open the Session\n"
            "Explorer — per-conversation stats and full transcripts.\n\n"
            f"MCP proxy: http://127.0.0.1:{self.mcp_proxy_port}/mcp\n"
            + "\n".join(mcp_lines) + "\n\n"
            f"LLM proxy: http://127.0.0.1:{self.llm_proxy_port}\n"
            "  Set ANTHROPIC_BASE_URL to the LLM proxy URL."
        )
        alert.addButtonWithTitle_("OK")
        _show_modal(alert)

    # ── Formatting helpers ───────────────────────────────────────────────────

    def _fmt_chars(self, chars: int) -> str:
        if chars >= 1_000_000:
            return f"{chars / 1_000_000:.1f}M"
        elif chars >= 1_000:
            return f"{chars / 1_000:.1f}k"
        return str(chars)

    def _fmt_tokens(self, tokens: int) -> str:
        if tokens >= 1_000_000:
            return f"{tokens / 1_000_000:.1f}M"
        elif tokens >= 1_000:
            return f"{tokens / 1_000:.1f}k"
        return str(tokens)

    def _toggle_optimizer(self, sender):
        self._optimizer_pipeline.enabled = not self._optimizer_pipeline.enabled
        sender.state = self._optimizer_pipeline.enabled
        self._config.setdefault("optimizer", {})["enabled"] = self._optimizer_pipeline.enabled
        save_config(self._config)

    def _quit(self, _):
        rumps.quit_application()
