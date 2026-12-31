"""Configure Claude Code to use this Voitta Desktop, at the user level: the one implementation every front end calls.

    macOS:  Settings → Actions → Configure Claude      (ui/actions.py)
    any:    terminal UI, Ctrl+D                        (ui/tui/app.py)
    any:    python app.py --configure-claude           (app.py; one-shot, prints each step, exit 0 / 1)

Three places Claude Code reads, each reported as its own step:

    LLM proxy   ~/.claude/settings.json  env.ANTHROPIC_BASE_URL → this app's LLM proxy (claude_link.py)
    MCP entry   ~/.claude.json           the user-scope "voitta" HTTP entry → this app's MCP proxy, with the
                                         per-window header script (llmgw/window_header.py)
    /llm mod    claude plugin install    voitta-llm (/llm, /voitta-store, the /mcp tool popup)

Nothing here needs the proxies to be running: it only writes what Claude Code will read, and runs the `claude` CLI.
The person's intent ("Claude Code should use Voitta") is recorded in apps.json as claude_link.armed, so a running app
keeps it wired (re-armed on start, disarmed on quit; mcp_lifecycle.py).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from config import save_config

logger = logging.getLogger("voitta-desktop.claude_setup")


@dataclass
class Step:
    step: str
    ok: bool
    detail: str
    log: list | None = None

    def to_json(self) -> dict:
        out = {"step": self.step, "ok": self.ok, "detail": self.detail}
        if self.log is not None:
            out["log"] = self.log
        return out


@dataclass
class LinkResult:
    """What applying a Connect/Disconnect plan to settings.json changed in Voitta's own state."""
    armed: bool
    notes: list[str] = field(default_factory=list)
    upstream_changed_to: str | None = None


def apply_link_plan(app, plan) -> LinkResult:
    """Write a Connect/Disconnect plan to ~/.claude/settings.json and record the person's intent in apps.json.

    ``app`` provides ``_config``, ``llm_upstream_url`` and ``claude_link_armed`` (AppBase); both are updated. Raises
    if settings.json can't be written. The returned notes say what the person should know (a restart needed)."""
    from claude_link import apply_changes
    apply_changes(plan)
    result = LinkResult(armed=plan.target == "connect")
    # Connect → armed, so the next start re-arms after the quit-time disarm; Disconnect → not armed, so quit stops
    # touching settings.json.
    app.claude_link_armed = result.armed
    keep_warm = getattr(app, "_keep_warm", None)
    if keep_warm is not None and not result.armed:
        keep_warm.forget()
    app._config.setdefault("claude_link", {})["armed"] = result.armed
    # An upstream the person had set (their own ANTHROPIC_BASE_URL) becomes Voitta's upstream, and a stale Voitta URL
    # saved there is replaced by Anthropic's. The running LLM proxy switches at once.
    if plan.voitta_upstream_change is not None:
        new_upstream = plan.voitta_upstream_change.new
        app._config.setdefault("llm_proxy", {})["upstream_url"] = new_upstream
        app.llm_upstream_url = new_upstream
        proxy = getattr(app, "_proxy", None)
        if proxy is not None:
            proxy.set_upstream(new_upstream)
        result.upstream_changed_to = new_upstream
        result.notes.append(f"Voitta's upstream is now {new_upstream}")
    save_config(app._config)
    return result


def configure_llm_proxy(app) -> Step:
    """Point Claude Code's ANTHROPIC_BASE_URL at this app's LLM proxy."""
    from claude_link import load_claude_settings, plan_connect, settings_file_is_malformed
    if settings_file_is_malformed():
        return Step("LLM proxy", False,
                    "~/.claude/settings.json is not valid JSON; fix it by hand, then run this again.")
    plan = plan_connect(load_claude_settings(), app.llm_proxy_port, app.llm_upstream_url)
    if plan.is_noop and app.claude_link_armed:
        return Step("LLM proxy", True, "already set")
    try:
        result = apply_link_plan(app, plan)
    except Exception as e:
        logger.error("configure claude: settings.json failed: %s", e, exc_info=True)
        return Step("LLM proxy", False, str(e)[:300])
    return Step("LLM proxy", True, "; ".join(result.notes) or "ANTHROPIC_BASE_URL set")


async def configure_mcp_and_mod(llm) -> list[Step]:
    """The "voitta" MCP entry and the /llm mod, through Claude Code's own CLI. ``llm`` is the app's LlmAccounts."""
    if not llm._claude_bin():
        missing = "Claude Code (the `claude` command) is not installed or not on PATH; install it, then run this again"
        return [Step("MCP entry", False, missing), Step("/llm mod", False, missing)]
    steps: list[Step] = []
    try:
        status, log = await llm.configure_mcp_entry()
        steps.append(Step("MCP entry", status in ("set", "other_helper"), entry_detail(status), log))
    except Exception as e:
        logger.exception("configure claude: MCP entry failed")
        steps.append(Step("MCP entry", False, f"{type(e).__name__}: {e}"))
    try:
        mod = await llm.install_mod(reinstall=False)
        steps.append(Step("/llm mod", bool(mod.get("ok")),
                          f"voitta-llm {mod.get('installed')}" if mod.get("ok") else (mod.get("error") or "install failed"),
                          mod.get("steps")))
    except Exception as e:
        logger.exception("configure claude: /llm mod failed")
        steps.append(Step("/llm mod", False, f"{type(e).__name__}: {e}"))
    return steps


async def configure(app) -> list[Step]:
    """All three steps, in order. Each step runs and reports even if an earlier one failed."""
    steps = [configure_llm_proxy(app)]
    steps += await configure_mcp_and_mod(app._llm)
    logger.info("configure claude: %s", [(s.step, s.ok) for s in steps])
    return steps


def entry_detail(status: str) -> str:
    return {
        "set": "voitta → this Voitta's MCP proxy, with the header script",
        "other_helper": "voitta → this Voitta's MCP proxy; it keeps your own header script, "
                        "so /mcp can't give one window its own tools",
        "not_http": "voitta is not an HTTP entry (set up by hand?); left alone",
        "no_entry": "could not add the voitta entry (see the log)",
        "missing": "could not add the header script (see the log)",
        "stale": "could not repair the header script (see the log)",
    }.get(status, status)
