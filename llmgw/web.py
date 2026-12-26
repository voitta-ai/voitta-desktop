"""The LLM accounts page and its API, served on the LLM proxy's own port.

  /_voitta/llm/                 the page (also embedded in Settings → LLMs)
  /_voitta/llm/api/*            its JSON API, and the /llm mod's
  /_voitta/llm/login/*          start a browser login
  /callback                     Claude login redirect (the path Claude's OAuth client allows)
  :1455/auth/callback           ChatGPT login redirect (listener runs only during a login)

``LlmAccounts`` also owns the router and its HTTP session; the proxy calls
``start``/``stop`` around its own lifecycle and ``router.route`` per request.
"""

import asyncio
import functools
import hashlib
import json
import logging
import os
import secrets
import shutil
import time
import urllib.parse
from pathlib import Path

import aiohttp
from aiohttp import web

from . import config, conversations, images, oauth, providers, window_header
from .context import ContextRecorder
from .router import _SAFE_ID, GatewayError, Router, RoutingJournal
from .store import AS_IS, AccountStore, SessionPicks, public_view

log = logging.getLogger("voitta-desktop.llm")

PREFIX = "/_voitta/llm"
STATIC = Path(__file__).parent / "static"
# The /llm mod ships beside this package as a local plugin marketplace.
MOD_DIR = Path(__file__).parent / "mod"
MOD_MARKETPLACE, MOD_NAME = "voitta", "voitta-llm"
# An optional mod from the same marketplace: a washing machine by the prompt while Claude works
# (/washer on, /washer off; off until switched on). Settings → Actions installs and uninstalls it.
WASHER_NAME = "voitta-washer"
# A GUI app's PATH has none of the places `claude` is installed to.
_CLAUDE_DIRS = ("~/.local/bin", "~/.claude/local", "/opt/homebrew/bin", "/usr/local/bin")


def _with_images(view: dict, account: dict) -> dict:
    """The account view plus what the Images control shows: the setting, and
    per model in use the limit applied and where it comes from."""
    if account.get("kind") == "as_is":
        return view
    mapping = account.get("models") or {}
    # A Background model answered by another account follows that account's limits.
    used = [(tier, mapping[tier]) for tier in ("big", "small")
            if mapping.get(tier) and not (tier == "small" and mapping.get("small_via"))]
    if account.get("models") is None:  # native Claude: no mapping; show what was learned
        used = [(None, m) for m in (account.get("image_limits") or {})]
    per_model = []
    for tier, model in used:
        limit, source = images.limit_for(account, model)
        learned = (account.get("image_limits") or {}).get(model)
        per_model.append({"tier": tier, "model": model, "limit": limit, "source": source,
                          "learned": learned})
    view["images"] = {"setting": images.setting(account), "models": per_model}
    return view


def _same_origin(handler):
    """A browser page elsewhere must not drive this API; Claude Code and the
    mod send no Origin, the page itself sends its own."""
    @functools.wraps(handler)
    async def wrapped(self, request):
        origin = request.headers.get("Origin")
        if origin and origin not in self.self_origins:
            return web.json_response({"error": "cross-origin request refused"}, status=403)
        return await handler(self, request)
    return wrapped


class LlmAccounts:
    def __init__(self, port: int, data_dir: Path = config.DATA_DIR, *,
                 conversations_dir: Path | None = None, claude_projects: list[Path] | None = None):
        self.port = port
        self.ui_url = f"http://localhost:{port}{PREFIX}/"
        self.self_origins = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}
        providers.SERVICES.load(data_dir / "services.json")
        self.store = AccountStore(data_dir / "accounts.json")
        self.picks = SessionPicks(data_dir / "sessions.json")
        self.pending = oauth.PendingLogins(data_dir / "invites.json")
        self.journal = RoutingJournal(data_dir / "routes")
        self.context = ContextRecorder(data_dir / "context")
        # Beside llm/, not inside it: ~/.voitta-desktop/conversations.
        self.conversations_dir = conversations_dir or data_dir.parent / "conversations"
        self.claude_projects = claude_projects
        self.device_invites: dict[str, dict] = {}
        # /mcp per-window tool popups (the voitta-llm mod); the app sets
        # tool_gate to a callable returning the MCP server's ToolGateMiddleware.
        self.tool_gate = None
        # The MCP proxy URL Claude Code should use ("voitta" entry); set by the app.
        self.mcp_url: str | None = None
        self._popups: dict[str, dict] = {}
        self.window_header_script = window_header.script_path(data_dir.parent)
        self.http: aiohttp.ClientSession | None = None
        self.router: Router | None = None
        self._openai_runner: web.AppRunner | None = None
        self._openai_timer: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._refresher: asyncio.Task | None = None

    # ---- lifecycle (called by the proxy) -------------------------------------

    async def start(self):
        timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=600)
        self.http = aiohttp.ClientSession(timeout=timeout)
        self.router = Router(self.store, self.picks, self.http, ui_url=self.ui_url, self_origins=self.self_origins,
                             journal=self.journal)
        await asyncio.to_thread(self.journal.prune)
        await asyncio.to_thread(self.context.prune)
        self._refresher = asyncio.create_task(self._refresh_loop(), name="llm-token-refresh")

    async def stop(self):
        if self._refresher:
            self._refresher.cancel()
        await self._stop_openai_listener()
        for d in self.device_invites.values():
            if d.get("task"):
                d["task"].cancel()
        for task in list(self._background):
            task.cancel()
        if self.http:
            await self.http.close()

    def add_routes(self, router: web.UrlDispatcher):
        r, p = router, PREFIX
        r.add_get(p, self.index_redirect)
        r.add_get(p + "/", self.index)
        r.add_get("/callback", self.claude_callback)
        r.add_get(p + "/login/claude", self.claude_login)
        r.add_get(p + "/login/openai", self.openai_login)
        r.add_get(p + "/api/state", self.state)
        r.add_post(p + "/api/invites", self.create_invite)
        r.add_delete(p + "/api/invites/{state}", self.cancel_invite)
        r.add_post(p + "/api/device-invites", self.create_device_invite)
        r.add_delete(p + "/api/device-invites/{id}", self.cancel_device_invite)
        r.add_post(p + "/api/login/claude/manual", self.claude_manual_finish)
        r.add_post(p + "/api/accounts", self.add_api_key_account)
        r.add_post(p + "/api/services", self.add_service)
        r.add_delete(p + "/api/services/{id}", self.remove_service)
        r.add_post(p + "/api/services/{id}/restore", self.restore_service)
        r.add_post(p + "/api/accounts/{id}/activate", self.activate)
        r.add_get(p + "/api/llm/options", self.llm_options)
        r.add_put(p + "/api/llm/sessions/{session}", self.llm_pick)
        r.add_post(p + "/api/conversations", self.store_conversation)
        r.add_get(p + "/api/mod", self.mod_status)
        r.add_post(p + "/api/mod/install", self.mod_install)
        r.add_post(p + "/api/tool-popup", self.tool_popup_start)
        r.add_get(p + "/api/tool-popup/{id}", self.tool_popup_status)
        r.add_post(p + "/api/accounts/{id}/refresh", self.refresh)
        r.add_post(p + "/api/accounts/{id}/test", self.test_account)
        r.add_post(p + "/api/accounts/{id}/models", self.refresh_models)
        r.add_post(p + "/api/accounts/{id}/image-limits/forget", self.forget_image_limit)
        r.add_patch(p + "/api/accounts/{id}", self.update_account)
        r.add_delete(p + "/api/accounts/{id}", self.delete_account)

    def _fetch_catalog_soon(self, account_id: str):
        account = self.store.get(account_id)
        if account:
            task = asyncio.create_task(self.router.refresh_catalog(account))
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _refresh_loop(self):
        while True:
            try:
                await self.router.refresh_expiring()
            except Exception:
                log.exception("token refresh sweep failed")
            self._refresh_stale_catalogs()
            await asyncio.sleep(config.REFRESH_SWEEP_EVERY_S)

    def _refresh_stale_catalogs(self) -> list[str]:
        """Model lists go stale as providers add models: re-read each signed-in
        account's once a day (and at start, any never read, and any Venice list
        saved before it carried prices)."""
        def stale_list(a):
            catalog = a.get("catalog") or {}
            if time.time() - (catalog.get("fetched_at") or 0) > config.CATALOG_MAX_AGE_S:
                return True
            listed = catalog.get("models") or []
            return a["provider"] == "venice" and bool(listed) and not any("price" in m for m in listed)
        stale = [a["id"] for a in self.store.list() if a["status"] != "needs_login" and stale_list(a)]
        for account_id in stale:
            self._fetch_catalog_soon(account_id)
        return stale

    # ---- the page ----------------------------------------------------------------

    async def index_redirect(self, request):
        raise web.HTTPFound(PREFIX + "/")

    async def index(self, request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @_same_origin
    async def state(self, request):
        # The answer holds API keys in full. A page on another site that got
        # its name pointed at 127.0.0.1 (DNS rebinding) sends no Origin on a
        # same-origin GET, but its own Host.
        if request.host.split(":")[0] not in ("localhost", "127.0.0.1"):
            return web.json_response({"error": "unknown host"}, status=403)
        known = {**providers.PRESETS, **providers.SERVICES.custom}
        return web.json_response({
            "port": self.port,
            "active": self.store.active_id,
            "accounts": [_with_images(public_view(a), a) for a in self.store.list()],
            "windows": self._windows_view(),
            "presets": {k: {"label": p["label"], "auth": p["auth"], "base_url": p["base_url"], "kind": p["kind"],
                            "models": p["models"]} for k, p in known.items()},
            "services": self._services_view(),
            "service_kinds": providers.SERVICE_KINDS,
            "requests": list(self.router.requests)[:50],
            "invites": self.pending.invites("claude"),
            "device_invites": self._device_view(),
            "now": time.time(),
        })

    def _added(self, result: dict, provider: str):
        account, replaced = self.store.upsert(provider, result["identity"], result["label"],
                                              result["credentials"], info=result["info"])
        log.info("%s account %s", "replaced" if replaced else "added", account["id"])
        self._fetch_catalog_soon(account["id"])
        q = urllib.parse.urlencode({"added": account["label"], "replaced": int(replaced)})
        raise web.HTTPFound(f"{self.ui_url}?{q}")

    def _failed(self, message: str):
        raise web.HTTPFound(f"{self.ui_url}?{urllib.parse.urlencode({'error': message})}")

    # ---- Claude login --------------------------------------------------------

    async def claude_login(self, request):
        url = oauth.claude_authorize_url(self.pending, f"http://localhost:{self.port}/callback")
        raise web.HTTPFound(url)

    async def claude_callback(self, request):
        q = request.query
        if "error" in q:
            self._failed(f"Claude login: {q.get('error_description') or q['error']}")
        try:
            login = self.pending.pop(q.get("state", ""))
            result = await oauth.claude_exchange(self.http, q["code"], login, q["state"])
        except (oauth.OAuthError, KeyError, aiohttp.ClientError) as e:
            self._failed(f"Claude login failed: {e}")
        self._added(result, "claude")

    @_same_origin
    async def create_invite(self, request):
        """An authorize link for someone else (or a browser on another machine).

        Anthropic's own redirect page shows them a ``code#state`` to send back;
        no callback to this machine is needed.
        """
        note = ((await request.json()).get("note") or "").strip()[:80]
        url = oauth.claude_authorize_url(self.pending, oauth.CLAUDE["manual_redirect_uri"], invite_note=note)
        return web.json_response({"url": url, "invites": self.pending.invites("claude")})

    @_same_origin
    async def cancel_invite(self, request):
        self.pending.discard(request.match_info["state"])
        return web.json_response({"invites": self.pending.invites("claude")})

    @_same_origin
    async def claude_manual_finish(self, request):
        pasted = "".join((await request.json()).get("code", "").split())
        code, _, state = pasted.partition("#")
        if not state:
            # Just the code: fine as long as only one invite is waiting.
            invites = self.pending.invites("claude")
            if len(invites) != 1:
                return web.json_response({"error": "Paste the whole code including the part after '#' "
                                                   "(it says which invite it answers)."}, status=400)
            state = invites[0]["state"]
        try:
            login = self.pending.get(state)
            result = await oauth.claude_exchange(self.http, code, login, state)
        except (oauth.OAuthError, aiohttp.ClientError) as e:
            # The invite stays open: a mistyped or stale code can be retried with a fresh one.
            return web.json_response({"error": f"{e} The link is still valid; they can open it "
                                               f"again for a new code."}, status=400)
        self.pending.discard(state)
        if login.get("note"):
            result["info"]["invited_as"] = login["note"]
        account, replaced = self.store.upsert("claude", result["identity"], result["label"],
                                              result["credentials"], info=result["info"])
        log.info("%s account %s via invite", "replaced" if replaced else "added", account["id"])
        self._fetch_catalog_soon(account["id"])
        return web.json_response({"account": public_view(account), "replaced": replaced})

    # ---- ChatGPT device-code invite --------------------------------------------
    # OpenAI's device codes live ~15 minutes, so these stay in memory; a
    # restart cancels them and a new code is needed.

    def _device_view(self) -> list[dict]:
        return [{k: v for k, v in d.items() if k not in ("task", "device_auth_id")}
                for d in self.device_invites.values()]

    @_same_origin
    async def create_device_invite(self, request):
        note = ((await request.json()).get("note") or "").strip()[:80]
        try:
            device = await oauth.openai_device_start(self.http)
        except (oauth.OAuthError, aiohttp.ClientError) as e:
            return web.json_response({"error": str(e)}, status=502)
        invite_id = device["device_auth_id"][-12:]
        entry = {"id": invite_id, "note": note, "user_code": device["user_code"],
                 "url": oauth.OPENAI["device_page"], "expires": device["expires_at"],
                 "status": "waiting", "detail": "", "device_auth_id": device["device_auth_id"]}
        self.device_invites[invite_id] = entry
        entry["task"] = asyncio.create_task(self._poll_device(entry, device))
        return web.json_response({"invite": self._device_view()[-1]})

    async def _poll_device(self, entry: dict, device: dict):
        try:
            while True:
                await asyncio.sleep(device["interval"])
                if time.time() > device["expires_at"]:
                    entry.update(status="expired", detail="The code expired before it was approved.")
                    return
                try:
                    result = await oauth.openai_device_poll(self.http, device)
                except aiohttp.ClientError as e:
                    log.warning("device poll %s: %s", entry["id"], e)  # network blip: the next poll retries
                    continue
                if result is None:
                    continue
                if entry["note"]:
                    result["info"]["invited_as"] = entry["note"]
                account, replaced = self.store.upsert("openai", result["identity"], result["label"],
                                                      result["credentials"], info=result["info"])
                log.info("%s account %s via device code", "replaced" if replaced else "added", account["id"])
                self._fetch_catalog_soon(account["id"])
                entry.update(status="added", detail=("Re-logged in " if replaced else "Added ") + account["label"])
                return
        except oauth.OAuthError as e:
            entry.update(status="failed", detail=str(e))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("device login %s", entry["id"])
            entry.update(status="failed", detail=f"unexpected error: {e}")
        finally:
            entry["task"] = None

    @_same_origin
    async def cancel_device_invite(self, request):
        entry = self.device_invites.pop(request.match_info["id"], None)
        if entry and entry.get("task"):
            entry["task"].cancel()
        return web.json_response({"device_invites": self._device_view()})

    # ---- ChatGPT login -------------------------------------------------------

    async def openai_login(self, request):
        try:
            await self._start_openai_listener()
        except OSError:
            self._failed(f"Port {oauth.OPENAI['callback_port']} is busy (a Codex login in progress?). "
                         "Finish or cancel it and try again.")
        raise web.HTTPFound(oauth.openai_authorize_url(self.pending))

    async def _start_openai_listener(self):
        if self._openai_runner is None:
            app = web.Application()
            app.router.add_get("/auth/callback", self.openai_callback)
            runner = web.AppRunner(app)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", oauth.OPENAI["callback_port"]).start()
            except OSError:
                await runner.cleanup()
                raise
            self._openai_runner = runner
            log.info("listening on :%s for the ChatGPT login", oauth.OPENAI["callback_port"])
        if self._openai_timer:
            self._openai_timer.cancel()
        self._openai_timer = asyncio.create_task(self._stop_openai_listener_later())

    async def _stop_openai_listener_later(self):
        await asyncio.sleep(oauth.PENDING_TTL_S)
        self._openai_timer = None
        await self._stop_openai_listener()

    async def _stop_openai_listener(self):
        if self._openai_timer:
            self._openai_timer.cancel()
            self._openai_timer = None
        if self._openai_runner:
            runner, self._openai_runner = self._openai_runner, None
            await runner.cleanup()

    async def openai_callback(self, request):
        q = request.query
        try:
            if "error" in q:
                self._failed(f"ChatGPT login: {q.get('error_description') or q['error']}")
            try:
                login = self.pending.pop(q.get("state", ""))
                result = await oauth.openai_exchange(self.http, q["code"], login)
            except (oauth.OAuthError, KeyError, aiohttp.ClientError) as e:
                self._failed(f"ChatGPT login failed: {e}")
            self._added(result, "openai")
        finally:
            if not self.pending.any_for("openai"):
                # Shut the listener down after this response has gone out.
                asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self._stop_openai_listener()))

    # ---- account management --------------------------------------------------

    def _account(self, request, *, allow_as_is=False) -> dict:
        account_id = request.match_info["id"]
        if account_id == AS_IS and not allow_as_is:
            raise web.HTTPBadRequest(text="'As is' is Claude Code's own login; there is nothing to change here")
        account = self.store.get(account_id)
        if not account:
            raise web.HTTPNotFound(text="no such account")
        return account

    # ---- /llm: per-window picks (the voitta-llm mod calls these) -------------

    def _llm_option(self, account: dict) -> dict:
        models = account.get("models") or {}
        if account["kind"] == "as_is":
            provider_label = "Claude Code's own login"
        else:
            provider_label = (providers.SERVICES.get(account["provider"]) or {}).get("label", account["provider"])
        return {"id": account["id"], "label": account["label"], "provider": account["provider"],
                "provider_label": provider_label, "status": account["status"],
                "status_detail": account.get("status_detail", ""),
                "main": models.get("big") or None, "background": models.get("small") or None}

    def options(self) -> list[dict]:
        """Every choice, "As is" first: for the mod and the menu bar."""
        return [self._llm_option(self.store.get(AS_IS))] + [self._llm_option(a) for a in self.store.list()]

    def _llm_view(self, session_id: str) -> dict:
        default = self.store.get(self.store.active_id) if self.store.active_id else None
        return {
            "session": session_id,
            "pick": self.picks.get(session_id) if session_id else None,
            "default": self._llm_option(default) if default else None,
            "options": self.options(),
            "ui": "Voitta Desktop → Settings → LLMs",
        }

    @_same_origin
    async def llm_options(self, request):
        return web.json_response(self._llm_view(request.query.get("session", "")))

    @_same_origin
    async def llm_pick(self, request):
        session_id = request.match_info["session"]
        account_id = (await request.json()).get("account")
        if account_id in (None, "", "default"):
            self.picks.set(session_id, None)
        elif not self.store.get(account_id):
            return web.json_response({"error": f"no account {account_id!r}"}, status=400)
        else:
            self.picks.set(session_id, account_id)
        log.info("window %s: %s", session_id[:8], account_id or "default")
        return web.json_response(self._llm_view(session_id))

    def is_as_is(self, session_id: str) -> bool:
        """Whether this window's requests now go out with Claude Code's own login."""
        try:
            account, _ = self.router.resolve(session_id)
        except GatewayError:
            return False
        retval = account["kind"] == "as_is"
        return retval

    def record_context(self, headers: dict, system, tools, model):
        """The tracker's listener: keep this window's system prompt and tools."""
        self.context.submit(asyncio.get_running_loop(), headers, system, tools, model)

    # ---- /voitta-store: keep this window's conversation --------------------------

    @_same_origin
    async def store_conversation(self, request):
        data = await request.json()
        session_id = str(data.get("session") or "")
        if not _SAFE_ID.fullmatch(session_id):
            return web.json_response({"error": "a Claude Code session id is required"}, status=400)
        projects = self.claude_projects or conversations.claude_projects_dirs()
        transcript = conversations.find_transcript(session_id, data.get("transcript_path"), projects)
        if not transcript:
            return web.json_response({"error": f"Claude Code's transcript for session {session_id[:8]} "
                                               "was not found"}, status=404)
        pick = self.picks.get(session_id)
        effective = self.store.get(pick or self.store.active_id or "") or {}
        llm = {"window_pick": pick, "default": self.store.active_id,
               "account": {k: effective.get(k) for k in ("id", "label", "provider", "kind", "models", "options")},
               "route": "window" if pick else "default"}
        claude_code = {k: data[k] for k in ("model", "cwd", "entrypoint") if data.get(k)}
        routing = self.journal.read(session_id)

        meta = await asyncio.to_thread(conversations.store, self.conversations_dir, session_id, transcript,
                                       routing, claude_code=claude_code, llm=llm,
                                       context_dir=self.context.dir_for(session_id))
        log.info("stored conversation %s: %s", session_id[:8], meta["counts"])
        return web.json_response({"path": str(self.conversations_dir / session_id), "bytes": meta["bytes"],
                                  **meta["counts"]})

    # ---- the /llm mod: one-click install into Claude Code ---------------------

    @staticmethod
    def _claude_bin() -> str | None:
        path = os.pathsep.join([os.environ.get("PATH", "")] + [os.path.expanduser(d) for d in _CLAUDE_DIRS])
        return shutil.which("claude", path=path)

    async def _claude(self, *args: str) -> tuple[int, str]:
        return await self._claude_cmd("plugin", *args)

    async def _claude_cmd(self, *args: str) -> tuple[int, str]:
        claude = self._claude_bin()
        if not claude:
            return 127, "Claude Code (the `claude` command) was not found in PATH or " + ", ".join(_CLAUDE_DIRS)
        proc = await asyncio.create_subprocess_exec(
            claude, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, f"claude {' '.join(args[:3])} timed out"
        return proc.returncode, out.decode(errors="replace").strip()

    async def _mod_view(self) -> dict:
        available = json.loads((MOD_DIR / MOD_NAME / ".claude-plugin" / "plugin.json").read_text())["version"]
        code, out = await self._claude("list", "--json")
        if code != 0:
            return {"error": out[-500:], "available": available, "installed": None}
        mine = next((p for p in json.loads(out) if p["id"] == f"{MOD_NAME}@{MOD_MARKETPLACE}"), None)
        return {"available": available, "installed": mine and mine["version"],
                "enabled": bool(mine and mine["enabled"]), "error": None,
                "window_header": window_header.status(self.window_header_script)}

    @_same_origin
    async def mod_status(self, request):
        return web.json_response(await self._mod_view())

    @_same_origin
    async def mod_install(self, request):
        try:
            reinstall = bool((await request.json()).get("reinstall")) if request.can_read_body else False
        except (ValueError, AttributeError):
            reinstall = False
        result = await self.install_mod(reinstall)
        return web.json_response(result, status=200 if result["ok"] or result.get("installed") else 500)

    async def configure_mcp_entry(self) -> tuple[str, list[dict]]:
        """The user-scope ``voitta`` MCP entry: created if missing, pointed at
        this Voitta's MCP proxy, with the header script on it."""
        return await window_header.ensure_voitta_entry(self.window_header_script, self.mcp_url, self._claude_cmd)

    async def _marketplace_plan(self) -> list[tuple]:
        """The ``claude plugin`` commands that make Claude Code read this app's marketplace as it is now:
        re-registered if it points somewhere else (e.g. an older copy), refreshed if it is ours."""
        code, out = await self._claude("marketplace", "list", "--json")
        registered = next((m for m in json.loads(out) if m["name"] == MOD_MARKETPLACE), None) if code == 0 else None
        here = str(MOD_DIR)
        plan = []
        if registered and registered.get("path") != here:
            plan.append(("marketplace", "remove", MOD_MARKETPLACE))
            registered = None
        plan.append(("marketplace", "update", MOD_MARKETPLACE) if registered else ("marketplace", "add", here))
        return plan

    # ---- the washer mod: optional, installed and uninstalled from Settings → Actions ----

    async def washer_view(self) -> dict:
        """``{"available", "installed", "enabled", "error"}`` for the washer mod (slow: ``claude plugin list``)."""
        available = json.loads((MOD_DIR / WASHER_NAME / ".claude-plugin" / "plugin.json").read_text())["version"]
        code, out = await self._claude("list", "--json")
        if code != 0:
            return {"error": out[-500:], "available": available, "installed": None, "enabled": False}
        mine = next((p for p in json.loads(out) if p["id"] == f"{WASHER_NAME}@{MOD_MARKETPLACE}"), None)
        return {"available": available, "installed": mine and mine["version"],
                "enabled": bool(mine and mine["enabled"]), "error": None}

    async def install_washer(self) -> dict:
        """Install the washer mod, or bring an installed one to this app's version. It draws nothing until
        the person says ``/washer on``. Returns ``{"ok", "steps", **washer view}``."""
        steps, ref = [], f"{WASHER_NAME}@{MOD_MARKETPLACE}"

        async def run(*args):
            code, out = await self._claude(*args)
            steps.append({"command": "claude plugin " + " ".join(args), "exit": code, "output": out[-800:]})
            return code

        for args in [*await self._marketplace_plan(), ("install", ref)]:
            if await run(*args) != 0:
                return {"ok": False, "steps": steps, **await self.washer_view()}
        view = await self.washer_view()
        if view["installed"] != view["available"]:
            await run("update", ref)
            view = await self.washer_view()
        log.info("washer install: %s", [(s["command"], s["exit"]) for s in steps])
        return {"ok": bool(view["installed"]) and view["installed"] == view["available"], "steps": steps, **view}

    async def uninstall_washer(self) -> dict:
        """Remove the washer mod and what it kept (its on/off choice), so a later install starts off again.
        Returns ``{"ok", "steps", **washer view}``."""
        ref = f"{WASHER_NAME}@{MOD_MARKETPLACE}"
        code, out = await self._claude("uninstall", ref)
        steps = [{"command": f"claude plugin uninstall {ref}", "exit": code, "output": out[-800:]}]
        view = await self.washer_view()
        log.info("washer uninstall: exit %s", code)
        return {"ok": code == 0 and not view["installed"] and not view["error"], "steps": steps, **view}

    async def install_mod(self, reinstall: bool = False) -> dict:
        """Register the bundled marketplace (re-registering it if it points
        somewhere else, e.g. an older copy), then install or update the mod,
        and make the voitta MCP entry right. ``reinstall`` uninstalls the mod
        first (keeping its data): a plain install of an installed plugin does
        nothing. Returns ``{"ok", "steps", **mod view}``."""
        steps = []

        async def run(*args):
            code, out = await self._claude(*args)
            steps.append({"command": "claude plugin " + " ".join(args), "exit": code, "output": out[-800:]})
            return code, out

        plan = await self._marketplace_plan()
        if reinstall and (await self._mod_view()).get("installed"):
            plan.append(("uninstall", f"{MOD_NAME}@{MOD_MARKETPLACE}", "--keep-data"))
        plan.append(("install", f"{MOD_NAME}@{MOD_MARKETPLACE}"))
        for args in plan:
            code, _ = await run(*args)
            if code != 0:
                return {"ok": False, "steps": steps, **await self._mod_view()}
        view = await self._mod_view()
        if view["installed"] != view["available"]:
            await run("update", f"{MOD_NAME}@{MOD_MARKETPLACE}")
            view = await self._mod_view()
        # /mcp per-window tools need the voitta MCP entry to name its window.
        _, header_steps = await self.configure_mcp_entry()
        steps += header_steps
        view = await self._mod_view()
        log.info("mod %s: %s", "reinstall" if reinstall else "install", [(s["command"], s["exit"]) for s in steps])
        return {"ok": view["installed"] == view["available"], "steps": steps, **view}

    # ---- /mcp: one Claude Code window's own tools (the voitta-llm mod) ---------

    def _gate(self):
        try:
            return self.tool_gate() if self.tool_gate else None
        except Exception:
            return None

    @_same_origin
    async def tool_popup_start(self, request):
        try:
            window = str((await request.json()).get("window") or "")
        except (ValueError, AttributeError):
            return web.json_response({"error": "expected {\"window\": \"<pid>@<start>\"}"}, status=400)
        gate = self._gate()
        if gate is None or not hasattr(gate, "window_popup"):
            return web.json_response({"status": "not_linked", "detail": "Voitta's MCP server is not running"})
        why = gate.window_status(window)
        if why:
            log.info("/mcp tools popup for window %s: %s", window.split("@")[0], why)
            return web.json_response({"status": why})
        self._prune_popups()
        popup_id = secrets.token_hex(8)
        task = asyncio.create_task(gate.window_popup(window), name=f"tool-popup-{popup_id}")
        self._popups[popup_id] = {"task": task, "created": time.time()}
        return web.json_response({"id": popup_id, "status": "waiting"})

    @_same_origin
    async def tool_popup_status(self, request):
        entry = self._popups.get(request.match_info["id"])
        if entry is None:
            return web.json_response({"status": "unknown"}, status=404)
        task = entry["task"]
        try:
            wait = max(0.0, min(float(request.query.get("wait") or 0), 20.0))
        except ValueError:
            wait = 0.0
        if not task.done() and wait:
            await asyncio.wait({task}, timeout=wait)  # never cancels the popup
        if not task.done():
            return web.json_response({"status": "waiting"})
        try:
            return web.json_response(task.result())
        except Exception as e:
            log.exception("/mcp tools popup failed")
            return web.json_response({"status": "error", "detail": f"{type(e).__name__}: {e}"})

    def _prune_popups(self):
        cutoff = time.time() - 600
        for pid in [k for k, v in self._popups.items() if v["task"].done() and v["created"] < cutoff]:
            del self._popups[pid]

    def _windows_view(self) -> list[dict]:
        picks = self.picks.all()
        seen = self.router.sessions
        rows = []
        for sid in set(picks) | set(seen):
            s, pick = seen.get(sid, {}), picks.get(sid)
            if not s and time.time() - pick["picked_at"] > 86400:
                continue  # an old pick from a window that hasn't spoken since Voitta Desktop started
            picked = self.store.get(pick["account"]) if pick else None
            routed = self.store.get(s["account"]) if s.get("account") else None
            rows.append({"session": sid, "pick": pick["account"] if pick else None,
                         "pick_label": picked["label"] if picked else (pick["account"] if pick else None),
                         "routed_label": routed["label"] if routed else None, "route": s.get("route"),
                         "requests": s.get("requests", 0),
                         "last_seen": s.get("last_seen") or (pick or {}).get("used_at")})
        rows.sort(key=lambda r: -(r["last_seen"] or 0))
        return rows

    @_same_origin
    async def add_api_key_account(self, request):
        data = await request.json()
        provider = data.get("provider", "")
        try:
            p = providers.preset(provider)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if provider in providers.SERVICES.hidden:
            return web.json_response({"error": f"{p['label']} was removed; restore it under Services first"},
                                     status=400)
        key = (data.get("api_key") or "").strip()
        base_url = (data.get("base_url") or p["base_url"]).strip()
        if p["auth"] != "api_key" or not key or not base_url:
            return web.json_response({"error": "provider, api_key and base_url are required"}, status=400)
        fingerprint = hashlib.sha256(f"{base_url}|{key}".encode()).hexdigest()[:12]
        models = p["models"]
        account, replaced = self.store.upsert(
            provider, fingerprint, data.get("label") or f"{p['label'].split(' (')[0]} …{key[-4:]}",
            {"api_key": key}, base_url=base_url, models=dict(models) if models else None)
        self._fetch_catalog_soon(account["id"])
        return web.json_response({"account": public_view(account), "replaced": replaced})

    # ---- services: which providers accounts can be added for ------------------

    def _services_view(self) -> list[dict]:
        counts: dict[str, int] = {}
        for a in self.store.list():
            counts[a["provider"]] = counts.get(a["provider"], 0) + 1
        hidden = providers.SERVICES.hidden
        out = []
        for k, p in [*providers.PRESETS.items(), *providers.SERVICES.custom.items()]:
            out.append({"id": k, "label": p["label"], "kind": p["kind"], "auth": p["auth"], "base_url": p["base_url"],
                        "builtin": k in providers.PRESETS, "hidden": k in hidden, "accounts": counts.get(k, 0)})
        return out

    @_same_origin
    async def add_service(self, request):
        data = await request.json()
        try:
            service_id = providers.SERVICES.add(data.get("label") or "", data.get("kind") or "",
                                                data.get("base_url") or "")
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"id": service_id})

    @_same_origin
    async def remove_service(self, request):
        service_id = request.match_info["id"]
        if not providers.SERVICES.get(service_id):
            return web.json_response({"error": "no such service"}, status=404)
        if n := sum(1 for a in self.store.list() if a["provider"] == service_id):
            return web.json_response({"error": f"remove its {n} account{'s' if n > 1 else ''} first"}, status=409)
        try:
            providers.SERVICES.remove(service_id)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True})

    @_same_origin
    async def restore_service(self, request):
        try:
            providers.SERVICES.restore(request.match_info["id"])
        except KeyError:
            return web.json_response({"error": "no such removed service"}, status=404)
        return web.json_response({"ok": True})

    @_same_origin
    async def activate(self, request):
        self.store.set_active(self._account(request, allow_as_is=True)["id"])
        return web.json_response({"active": self.store.active_id})

    @_same_origin
    async def update_account(self, request):
        account = self._account(request)
        data = await request.json()
        options = {**account.get("options", {}), **data["options"]} if "options" in data else None
        if options and "max_images" in options:
            v = options["max_images"]
            if not (v == images.AUTO or (isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100)):
                return web.json_response({"error": "Images must be 'auto' or a number from 0 to 100"}, status=400)
        if (models_in := data.get("models")) is not None:
            if not isinstance(models_in, dict) or set(models_in) - {"big", "small", "small_via"} \
                    or not all(isinstance(v, str) for v in models_in.values()):
                return web.json_response({"error": "models takes big, small and small_via (strings)"}, status=400)
            via = models_in.get("small_via")
            if via == account["id"]:
                models_in.pop("small_via")
            elif via and not (via == AS_IS or self.store.get(via)):
                return web.json_response({"error": f"no such account for the Background model: {via}"}, status=400)
            elif not via:
                models_in.pop("small_via", None)
        self.store.update_settings(account["id"], label=data.get("label"), base_url=data.get("base_url"),
                                   models=data.get("models"), options=options)
        return web.json_response({"account": public_view(self.store.get(account["id"]))})

    @_same_origin
    async def forget_image_limit(self, request):
        """Forget a learned image limit, e.g. after the provider raised it."""
        account = self._account(request)
        model = (await request.json()).get("model")
        if not isinstance(model, str):
            return web.json_response({"error": "model is required"}, status=400)
        self.store.set_image_limit(account["id"], model, None)
        return web.json_response({"ok": True})

    @_same_origin
    async def delete_account(self, request):
        self.store.delete(self._account(request)["id"])
        return web.json_response({"active": self.store.active_id})

    @_same_origin
    async def refresh(self, request):
        account = self._account(request)
        if "refresh_token" not in account["credentials"]:
            return web.json_response({"error": "API-key accounts do not refresh"}, status=400)
        try:
            await self.router.credentials(account, force_refresh=True)
        except Exception as e:  # GatewayError or network trouble; show it in the UI
            return web.json_response({"error": getattr(e, "message", str(e))}, status=400)
        return web.json_response({"account": public_view(self.store.get(account["id"]))})

    @_same_origin
    async def refresh_models(self, request):
        catalog = await self.router.refresh_catalog(self._account(request))
        if catalog["error"]:
            return web.json_response({"error": catalog["error"]}, status=502)
        return web.json_response({"count": len(catalog["models"])})

    @_same_origin
    async def test_account(self, request):
        """A tiny Claude-Code-shaped request straight to this account (not through
        the proxy's middleware, so it never shows up as a conversation)."""
        account = self._account(request)
        body = {"model": "claude-haiku-4-5", "max_tokens": 64, "stream": False,
                "messages": [{"role": "user", "content": "Reply with exactly: ok"}]}
        if account["kind"] == "anthropic_oauth":
            body["system"] = [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}]
        entry = self.router._entry("/v1/messages", None)
        entry.update(account=account["label"], provider=account["provider"], route="test")
        started = time.monotonic()
        routed = await self.router.answer(account, "POST", "/v1/messages",
                                          {"anthropic-version": "2023-06-01", "content-type": "application/json"},
                                          json.dumps(body).encode(), entry)
        try:
            raw = await routed.read()
        finally:
            await routed.aclose()
        ms = int((time.monotonic() - started) * 1000)
        try:
            result = json.loads(raw)
        except ValueError:
            result = {"error": {"message": raw[:500].decode("utf-8", "replace")}}
        if routed.status != 200:
            return web.json_response({"ok": False, "status": routed.status, "ms": ms,
                                      "error": (result.get("error") or {}).get("message", result)})
        text = "".join(b.get("text", "") for b in result.get("content", []) if b["type"] == "text")
        return web.json_response({"ok": True, "ms": ms, "reply": text, "usage": result.get("usage")})
