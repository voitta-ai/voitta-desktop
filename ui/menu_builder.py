"""Menu construction + auth-state refresh for VoittaDesktopApp.

Mixin pulled out of menu.py. Owns the static menu shape (auth, LLM proxy,
conversations, bottom buttons) and the live refresh of auth-related
titles. Host attributes consumed:

  self.mcp_proxy_port, self.llm_proxy_port, self._config, self._auth,
  self._optimizer_pipeline, self._noop, self._active_app,
  self._menu_items, self._tracker,
  self._is_active, self._deauth_app, self._do_auth, self._set_active,
  self._toggle_optimizer, self._show_llm_tools_status, self.show_settings,
  self.show_session_explorer, self.show_about, self.show_help, self._quit.

Sets the host attributes ``self._llm_status``, ``self._optimize_toggle``,
``self._status_item``, ``self._conv_count_item`` while building.
"""
from __future__ import annotations

import rumps

from config import apps_for_backend
from runtime import runtime
from ui._native import _notify
from ui.main_thread import on_main_thread


class MenuBuilderMixin:
    """Mixin: top-level menu shape + per-app titles."""

    # ── Menu ─────────────────────────────────────────────────────────────────

    def _build_menu(self):
        menu_list = []

        # MCP server health: hidden unless it is broken or recently recovered
        # (ui/mcp_health_badge.py); clicking shows desktop.log in Finder.
        self._mcp_alert_item = rumps.MenuItem("MCP server", callback=self._reveal_desktop_log)
        self._mcp_alert_item._menuitem.setHidden_(True)
        menu_list.append(self._mcp_alert_item)

        # ── Auth section ─────────────────────────────────────────────────────
        auth_header = rumps.MenuItem("── Auth ─────────────────────────────────")
        auth_header.set_callback(self._noop)
        menu_list.append(auth_header)

        mcp_item = rumps.MenuItem(f"MCP  http://127.0.0.1:{self.mcp_proxy_port}/mcp")
        mcp_item.set_callback(self._noop)
        self._menu_items["mcp_proxy"] = mcp_item
        menu_list.append(mcp_item)

        for backend, label in (("rag", "RAG (voitta.ai)"), ("google_workspace", "Google Workspace")):
            backend_apps = apps_for_backend(self._config, backend)
            if backend == "google_workspace":
                backend_apps = [a for a in backend_apps if a["type"] != "microsoft"]
            if not backend_apps:
                continue
            header = rumps.MenuItem(label)
            header.set_callback(self._noop)
            menu_list.append(header)

            by_type = {}
            for app in backend_apps:
                by_type.setdefault(app["type"], []).append(app)

            for app_type, apps_of_type in by_type.items():
                if len(apps_of_type) == 1:
                    app = apps_of_type[0]
                    item = rumps.MenuItem("", callback=self._make_app_toggle(app["id"], backend))
                    self._menu_items[f"{backend}:{app['id']}"] = item
                    menu_list.append(item)
                else:
                    type_label = "Microsoft" if app_type == "microsoft" else "Google"
                    parent = rumps.MenuItem(type_label)
                    for app in apps_of_type:
                        sub_item = rumps.MenuItem(
                            "", callback=self._make_app_activate(backend, app["id"])
                        )
                        self._menu_items[f"{backend}:{app['id']}"] = sub_item
                        parent.add(sub_item)
                    menu_list.append(parent)
                    self._menu_items[f"{backend}:{app_type}:parent"] = parent

        # Jira
        jira_header = rumps.MenuItem("Jira")
        jira_header.set_callback(self._noop)
        menu_list.append(jira_header)
        jira_item = rumps.MenuItem("")
        jira_item.set_callback(self._noop)
        self._menu_items["jira"] = jira_item
        menu_list.append(jira_item)

        menu_list.append(None)

        # ── LLM Proxy section ────────────────────────────────────────────────
        proxy_header = rumps.MenuItem("── LLM Proxy ─────────────────────────")
        proxy_header.set_callback(self._noop)
        menu_list.append(proxy_header)

        self._llm_status = rumps.MenuItem(f"  http://127.0.0.1:{self.llm_proxy_port}")
        self._llm_status.set_callback(self._noop)
        menu_list.append(self._llm_status)

        self._optimize_toggle = rumps.MenuItem("  Optimize context", callback=self._toggle_optimizer)
        self._optimize_toggle.state = self._optimizer_pipeline.enabled
        menu_list.append(self._optimize_toggle)

        self._status_item = rumps.MenuItem("  LLM Tools Status", callback=self._show_llm_tools_status)
        menu_list.append(self._status_item)

        # The default LLM account: where Claude Code's requests go unless a
        # window picked its own with /llm. Refilled whenever accounts change.
        self._llm_menu = rumps.MenuItem("  LLM")
        menu_list.append(self._llm_menu)
        self._fill_llm_menu()

        # Recovery path for the tool gate. Its answer is cached for
        # REUSE_WINDOW_S so a client's retry (after its ~5s timeout) is served
        # without a second popup — but that also means a mistaken Cancel, which
        # disables every tool, would stick for the whole window with no way
        # back. This puts the next listing back to prompting immediately.
        menu_list.append(rumps.MenuItem("  Reset tool gate", callback=self._reset_tool_gate))

        menu_list.append(None)

        # ── Conversations ────────────────────────────────────────────────────
        # A single live-count item. Clicking it opens the Session Explorer
        # window (sidebar of conversations, Stats + Explorer tabs) — the
        # per-conversation menu entries this replaces lived in conv_menu.py.
        self._conv_count_item = rumps.MenuItem(
            "No conversations yet", callback=self.show_session_explorer
        )
        menu_list.append(self._conv_count_item)
        # What /voitta-store kept: survives restarts and updates, unlike the above.
        self._stored_item = rumps.MenuItem(self._stored_menu_title(), callback=self.show_stored_conversations)
        menu_list.append(self._stored_item)
        self._stored_watch()

        menu_list.append(None)

        # ── Bottom ───────────────────────────────────────────────────────────
        menu_list.append(rumps.MenuItem("About Voitta Desktop", callback=self.show_about))
        menu_list.append(rumps.MenuItem("Settings", callback=self.show_settings))
        menu_list.append(rumps.MenuItem("Voitta Browser…", callback=self._open_browser_settings))
        menu_list.append(rumps.MenuItem("Help", callback=self.show_help))
        menu_list.append(rumps.MenuItem("Quit", callback=self._quit))

        self.menu = menu_list

    @on_main_thread
    def _fill_llm_menu(self):
        item = getattr(self, "_llm_menu", None)
        llm = getattr(self, "_llm", None)
        if item is None or llm is None:
            return
        default = llm.store.active_id
        options = llm.options()

        def label(o):
            if o["id"] == "as-is":
                return "As is (Claude Code's own login)"
            text = o["label"] + (f" · {o['main']}" if o["main"] else "")
            return text + ("  ⚠ log in again" if o["status"] == "needs_login" else "")

        current = next((o for o in options if o["id"] == default), None)
        item.title = f"  LLM: {'As is' if not current or current['id'] == 'as-is' else current['label']}"
        if item._menu is not None:
            item.clear()
        for o in options:
            choice = rumps.MenuItem(label(o), callback=self._make_llm_default(o["id"]))
            choice.state = int(o["id"] == default)
            item.add(choice)
        item.add(rumps.separator)
        item.add(rumps.MenuItem("Manage LLM accounts…", callback=self._open_llm_settings))

    def _make_llm_default(self, account_id):
        def callback(_):
            # The store belongs to the runtime loop; change it there. Its
            # listener refills this menu.
            runtime.loop.call_soon_threadsafe(self._llm.store.set_active, account_id)
        return callback

    def _open_llm_settings(self, _):
        self._settings_initial_tab = "llms"
        self.show_settings(None)

    def _open_browser_settings(self, _):
        """Voitta Browser lives in Settings → Actions (install, remove, state)."""
        self._settings_initial_tab = "actions"
        self.show_settings(None)

    def _rebuild_menu(self):
        self._menu_items = {}
        self.menu.clear()
        self._build_menu()

    def _update_conv_count(self):
        """Refresh the '<N> conversations' menu item title. Counts main
        (non-anonymous, non-agent) conversations with at least one turn."""
        item = getattr(self, "_conv_count_item", None)
        if item is None:
            return
        convs = self._tracker.get_conversations_sorted()
        n = sum(
            1 for c in convs
            if c.turns and not c.parent_id and not c.id.startswith("anon-")
        )
        title = f"{n} conversation{'s' if n != 1 else ''}" if n else "No conversations yet"
        if item.title != title:
            item.title = title

    # ── Auth menu helpers ────────────────────────────────────────────────────

    def _app_menu_title(self, app, backend, is_submenu=False):
        state = self._auth.get((app["id"], backend), {})
        connected = state.get("token") is not None
        dot = "●" if connected else "○"
        profile = state.get("profile") or {}
        right = profile.get("email", "") if connected else "Not connected"
        name = app.get("name", app["type"].capitalize())
        prefix = ""
        if is_submenu and connected and self._is_active(backend, app["id"]):
            prefix = "✓ "
        return f"{prefix}{dot}  {name:<30} {right}"

    def _jira_menu_title(self):
        jira = self._config.get("jira", {})
        if jira.get("server_url") and jira.get("email") and jira.get("api_token"):
            project = jira.get("project", "")
            email = jira.get("email", "")
            dot = "●"
            if project:
                return f"{dot}  Jira Cloud                  {project} ({email})"
            return f"{dot}  Jira Cloud                  {email}"
        return "○  Jira Cloud                  Not configured"

    def _reset_tool_gate(self, _):
        """Forget the cached gate answer so the next tools/list re-prompts."""
        gate = getattr(self, "_tool_gate", None)
        if gate is None:
            _notify("Voitta Desktop", "Tool gate",
                    "The MCP proxy has not started yet.")
            return
        gate.rearm()
        _notify("Voitta Desktop", "Tool gate",
                "Reset — the next tool listing will prompt again.")

    @on_main_thread
    def _update_auth_state(self):
        """Refresh auth-related menu item titles.

        Safe to call from any thread — the decorator handles the crossing.
        Setting a MenuItem title goes straight to NSMenuItem.setTitle_, and
        AppKit objects must only be touched on the main thread; token
        refreshes and sign-in work both call this from off it, racing the
        2-second _refresh_menu timer, which is an occasional EXC_BAD_ACCESS.
        """
        for backend in ("rag", "google_workspace"):
            backend_apps = apps_for_backend(self._config, backend)
            by_type = {}
            for app in backend_apps:
                by_type.setdefault(app["type"], []).append(app)
            for app_type, apps_of_type in by_type.items():
                is_submenu = len(apps_of_type) > 1
                for app in apps_of_type:
                    key = f"{backend}:{app['id']}"
                    if key in self._menu_items:
                        self._menu_items[key].title = self._app_menu_title(
                            app, backend, is_submenu=is_submenu
                        )
                if is_submenu:
                    parent_key = f"{backend}:{app_type}:parent"
                    if parent_key in self._menu_items:
                        active_id = self._active_app.get((backend, app_type))
                        type_label = "Microsoft" if app_type == "microsoft" else "Google"
                        if active_id:
                            state = self._auth.get((active_id, backend), {})
                            profile = state.get("profile") or {}
                            email = profile.get("email", "")
                            if email:
                                type_label = f"{type_label} ({email})"
                        self._menu_items[parent_key].title = type_label

        if "jira" in self._menu_items:
            self._menu_items["jira"].title = self._jira_menu_title()

    def _make_app_toggle(self, app_id, backend):
        def callback(_):
            state = self._auth.get((app_id, backend), {})
            if state.get("token"):
                self._deauth_app(app_id, backend)
            else:
                runtime.run_blocking(self._do_auth, app_id, backend)
        return callback

    def _make_app_activate(self, backend, app_id):
        def callback(_):
            self._set_active(backend, app_id)
            state = self._auth.get((app_id, backend), {})
            if not state.get("token"):
                runtime.run_blocking(self._do_auth, app_id, backend)
        return callback
