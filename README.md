# Voitta Desktop

macOS menu bar app (and, on Linux, a terminal or headless app) that fuses two proxies into a single application:

- **LLM Proxy** (port 18900) — intercepts Claude API calls, routes each Claude Code window to a model account, tracks conversations, optionally optimizes context
- **MCP Auth Proxy** (port 18765) — unified FastMCP endpoint that aggregates RAG, Google Workspace, Jira and other MCP servers with automatic OAuth2 token injection, plus a built-in browser

The dog in your menu bar shows the active conversation count. Click it for auth status on top, then the LLM proxy and a conversation count that opens the Session Explorer.

## Contents

- [Architecture](#architecture)
- [Features](#features)
  - [A model account per window](#a-model-account-per-window)
  - [When a model refuses](#when-a-model-refuses)
  - [See what Claude Code sends](#see-what-claude-code-sends)
  - [Stored conversations](#stored-conversations)
  - [One MCP endpoint for your tools](#one-mcp-endpoint-for-your-tools)
  - [A browser for each window](#a-browser-for-each-window)
  - [Context optimizer](#context-optimizer)
- [Setup](#setup)
  - [1. Install](#1-install)
  - [2. Configure Claude Code](#2-configure-claude-code)
  - [3. Authenticate providers](#3-authenticate-providers)
  - [4. LLM accounts (optional)](#4-llm-accounts-optional)
  - [5. Voitta Browser (optional)](#5-voitta-browser-optional)
- [Ports](#ports)
- [What you see in the menu bar](#what-you-see-in-the-menu-bar)
- [Config storage](#config-storage)
- [MCP subprocess dependencies](#mcp-subprocess-dependencies)
- [Linux](#linux)
- [License](#license)

## Architecture

![Voitta Desktop architecture: Claude Code and Codex CLI connect to the LLM proxy and the MCP proxy, which run in one app and reach model accounts, MCP servers, sign-in providers and Chrome](docs/architecture.svg)

The diagram is drawn from [`docs/architecture.dot`](docs/architecture.dot)
(GraphViz). The command that renders it is at the top of that file.

## Features

Use Voitta Desktop to run Claude Code windows on different model accounts, to
see and keep what they send, and to give each window its own tools and browser
tabs.

### A model account per window

By default Claude Code's requests go to Anthropic with Claude Code's own
login (**As is**). Voitta Desktop can answer them from other accounts:

- Claude and ChatGPT subscriptions (browser login, or a link + code for
  someone else's account) and API-key providers (DeepSeek, Mistral, OpenAI,
  Venice, any Anthropic- or OpenAI-compatible endpoint). ChatGPT and the
  OpenAI-style providers (Mistral, OpenAI, Venice) are translated to and from
  the Anthropic Messages API. Claude and the Anthropic-compatible providers
  (DeepSeek) already speak it, so their requests are forwarded in that format.
- Each window picks its own account with `/llm`. The others use the default.
- Claude Code's background (Haiku) requests can go to another account.
- When a provider rejects a request with an error for holding too many images
  and names its limit, Voitta Desktop trims to that limit, sends the request
  again once and remembers the limit.
- Requests still pass every optimizer first. There is no fallback: a failing
  account returns its error to Claude Code, and a refused request is not sent
  to another account (see [When a model refuses](#when-a-model-refuses)).

Setup: [LLM accounts](#4-llm-accounts-optional). See `llmgw/__init__.py`.

### When a model refuses

Some Claude models run safety classifiers that can decline a request.
Anthropic's list includes Fable, Opus 5, Opus 5.5, Sonnet 5.5 and Haiku 5.5. A
refusal is not an HTTP error: the API answers with 200 and
`stop_reason: "refusal"`, and `stop_details.category` names the policy area
(`cyber`, `bio` and others) or is `null`. Benign security and biology work can
trip it, and so can the first request of a session, which carries `CLAUDE.md`
and git status
([Claude Code](https://code.claude.com/docs/en/model-config#check-what-triggered-fallback)).
See Anthropic's
[Refusals and fallback](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback).

**What Claude Code does.** Claude Code 2.1.219 or later can switch a flagged
request to a fallback model, which depends on the model that refused and the
category. Some combinations have none, such as biology on Sonnet 5.5 or Opus 5,
and the turn then ends with the refusal, shown as an API error. Claude Code
shows a notice and stays on the
fallback model. **Switch models when a message is flagged** in `/config` lets
you decide each time. See [Automatic model fallback](https://code.claude.com/docs/en/model-config#automatic-model-fallback).
In the check described at the end of this section, Claude Code sent the refused
request once more on the same model, with a note that the response was stopped,
before it switched or gave up.

**What Voitta Desktop does.** It never retries a refusal and never sends one to
another account. It sends a request again by itself in two cases, neither a
refusal: a provider's error for too many images (above), and a 401 on a Claude
or ChatGPT subscription login, after the token is refreshed. The routing
journal, which has one line per model request (account, model asked, model
sent, status), records a refused request with status 200 like any answer, and
Voitta Desktop adds no marker for it in the menu or the viewer. What differs by
account is what Claude Code receives, and so what its switch can do:

| Account | What Claude Code receives | What follows in Claude Code 2.1.333 |
|---|---|---|
| As is, Claude (subscription) | The refusal as the API sent it, category included. | Its switch works: the fallback model's name goes upstream unchanged. |
| Anthropic-compatible (DeepSeek, other) | The upstream's answer as it is. | If the upstream's refusal carries a category and Claude Code switches, Voitta Desktop replaces the Claude name with the account's Main model (Background model for Haiku names), so the same model is asked again. The final error names a Claude model that did not answer. |
| OpenAI-compatible (Mistral, OpenAI, Venice, other) | A `content_filter` finish becomes a refusal with no category. Nothing else counts as one. | No switch: with no category, Claude Code ended the turn with an error that names the Claude model it asked for, not the one that answered. |
| ChatGPT (subscription) | An empty answer that ended normally. A refusal item, or an incomplete response with reason `content_filter`, is not translated. | Not tested. |

**What we recommend.**

- Don't push on in the refused conversation. Press Esc twice or run `/rewind`
  to a checkpoint before the flagged turn, then reword the prompt or take
  another approach. Sending the same request to the same model usually earns
  another refusal.
- To get another model's answer, pick another account for the window with
  `/llm` and send the prompt again. The next request goes there after the
  optimizers, with the conversation as Claude Code holds it (older tool results
  may arrive as `get_vt_object` references). Voitta Desktop never does this for
  you. An API-key or ChatGPT account uses its Main model, set in Settings →
  **LLMs**; a Claude subscription account uses the model Claude Code asks for.
- On As is and Claude accounts, leave Claude Code's switch on. On an
  Anthropic-compatible account it can only repeat the same model: start that
  window with `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` to skip it. Claude Code
  still sends the refused request once more first.
- If the first request of a session is flagged, try `claude --safe-mode` to see
  whether your customizations trigger it.

Checked on 2026-12-04 with Claude Code 2.1.333 and Voitta Desktop 0.2.9, started
headless on a scratch home, against fake upstreams. What Claude Code does is
Anthropic's behavior and may change.
`r-d/refusal-edit` is a separate experiment, not shipped: after a refusal it
offers Claude Code's rewind menu or puts the prompt back in the input box, can
start a fresh session that explains the stop, and doesn't switch models.

### See what Claude Code sends

- The menu's conversation count opens the Session Explorer: the live
  conversations with token totals and cache percentage, a per-turn chart of
  messages, tool calls and results, bash output, images and thinking with what
  the optimizer removed marked (the **Stats** tab), and each conversation's full
  transcript (the **Explorer** tab).
- A cache simulator estimates each turn's prompt-cache hit ratio and shows
  where a request first differs from the previous one. These are estimates,
  not billed numbers.
- Request logs go to `~/.voitta-desktop/logs/`. Each distinct system prompt is
  kept whole as `system_<hash>.json`. See [Config storage](#config-storage)
  for how long each file lasts.

### Stored conversations

The `/llm` mod, which [Configure Claude](#2-configure-claude-code) installs,
adds `/voitta-store`: Voitta Desktop copies the window's whole conversation
(Claude Code's transcript including compacted turns, its subagents, its system
prompt and tool definitions, and which account and model answered each
request) to `~/.voitta-desktop/conversations/<session id>/` (the transcript
files byte for byte, plus `meta.json` and the routing record). A one-second
toast confirms it; storing again replaces that window's copy with the newer
one.

**Stored conversations…** in the menu bar (with the count) opens a window to
browse them: search titles, projects and models; sort; filter by project. A
conversation shows its whole history, compacted turns included, with each
answer's model and, where Voitta's routing record identifies it, which account
and model actually answered. The Models & routing tab lists what was asked
for, what answered and every routed request. Export as Markdown, one JSON file
with everything, or Claude Code's own `.jsonl` (several at once → a `.zip`);
Reveal in Finder; Delete removes Voitta's copy only, never Claude Code's files.

### One MCP endpoint for your tools

- One MCP server for voitta.ai RAG, Google Workspace, Jira and other HTTP or
  stdio MCP servers, with credentials injected and OAuth tokens refreshed.
- A backend that is down doesn't break tool listing. An expired upstream
  session reconnects on the next call, without replaying the failed one, and a
  client's cancel is forwarded to the backend.
- The tool gate picks which tools each client sees. By default Claude Code
  gets a popup for this; Codex does not.
- Google and Microsoft sign-in use your own OAuth app registrations. Adding or
  removing a backend needs a restart. Some backends have
  [dependencies](#mcp-subprocess-dependencies).

With **Suppress popup for Claude Code** on, the mod's `/mcp` hook first shows
Voitta's tool popup for **that window only**; the answer applies to the window
at once (no reconnect) and lasts until it closes or Voitta restarts, while other
windows keep the saved selection. It needs Voitta's header script
(`~/.voitta-desktop/bin/claude-window-header`) on the user-level `voitta` MCP
entry, which Settings → Actions → **Configure Claude** adds with `claude mcp`;
it applies to windows opened after that. Windows without the mod are
unchanged.

### A browser for each window

Voitta Browser is built in. Each Claude Code window is its own agent in your
Chrome, with its own control, tabs and tab group (`Voitta · <project folder>`),
and gets Voitta Browser's tools, named `<prefix>_browser_*` (`Val_browser_*`
unless you change the MCP entry's prefix): page snapshots, clicking, filling
fields, screenshots, reading long lists, typing a stored secret and more. No
separate MCP server process runs. The Chrome extension uses Chrome's
`debugger` permission and works in the profile you load it into, with that
profile's logins.

Setup: [Voitta Browser](#5-voitta-browser-optional).

### Context optimizer

Off by default. Once on, it rewrites older content in the requests sent to the
model; Claude Code's own transcript is untouched.

- Old tool results, large old tool-call arguments and old images become
  references that the model can fetch back with `get_vt_object` until Voitta
  Desktop restarts. File reads, writes and edits keep their text. Old thinking
  blocks are dropped. The last 5 turns you typed are left alone (set per
  optimizer in Settings).
- Inside one long agent run, tool results older than the latest round-trips
  are replaced too.
- Bash output has ANSI codes stripped and whitespace trimmed.

Fewer tokens don't guarantee a lower bill: removing older content changes the
cached prompt prefix, so later requests can pay for extra cache writes. In the
measurements so far ([issue #5](https://github.com/voitta-ai/voitta-desktop/issues/5)),
turning the optimizer on cost more, not less:

- A replay of 12 recorded sessions (2026-11-13), on the optimizer code of that
  date: input-side cost 34.2% higher with the optimizer on.
- A live 8-prompt task (2026-12-01, 5 runs each way), on the same optimizer
  code as v0.2.7: a run cost 2.7 times as much, $0.498 against $0.183 by Claude
  Code's estimate (means).
- A live task of 55 commands in one prompt, run as three pairs with one run
  each way per pair: on 2026-12-01 with Claude Code 2.1.333, and twice on
  2026-12-07 with 2.1.337, the second time on the v0.2.9 release. It is the
  same task each time, so these are one result repeated, not three independent
  ones. The optimizer code is the same in all three pairs (v0.2.7's and
  v0.2.9's are identical). The trimming inside the run fired after 30 and 50
  tool results every time. The runs with the optimizer cost 16%, 14% and 19%
  more, $1.33 against $1.15, $1.35 against $1.18 and $1.36 against $1.15 by
  Claude Code's estimate, and 24%, 20% and 23% more without the first request
  (the two runs of a pair cached it differently).

Each pair is one run each way, so this task shows a direction and a range, not
a spread. That is why the optimizer is off by default. To turn it on, tick
**Optimize context** in the menu or in Settings; settings you saved earlier
are kept.

While it is on, Settings → Info shows what it actually did to the bill over
the last 7 days, measured from the usage Anthropic reports for each request:
the cost as billed against the cost of the same requests with nothing removed,
at the list prices on Anthropic's pricing page (read once at startup). Click
the figure for the breakdown: cache reads and writes avoided, the cache
rewrites its trims caused, the cost of fetching content back, and how many
requests could not be compared and why. A conversation that would already
have compacted without the optimizer is counted as context gained, not in
dollars. On a subscription these are estimates of usage, not charges.

A separate setting, **Five-minute cache for unattended runs** (Settings, off by
default), edits no content. On a subscription login Claude Code asks for the
one-hour prompt cache, written at 2x the input price; this asks for the
five-minute one, written at 1.25x, in `claude -p` runs. Interactive windows are
left alone, and with an API key there is nothing to change.

In live runs on 2026-12-30 it cost 19% to 22% less than off by Claude Code's
estimate, on Sonnet 5.5 and Opus 5.6, with answers as good: a task of 8 prompts
(5 runs each way per model) and one of 55 commands (3 runs each way per model).
None of those runs paused for five minutes. One pause of five minutes to an hour
rewrites the run's prompt and costs more than the setting saved: 21% more for
the whole run in a live test with one six-minute pause (Sonnet 5.5, 3 runs each
way). Details are in
[issue #19](https://github.com/voitta-ai/voitta-desktop/issues/19).

Claude Code can do this itself: start a run with
`CLAUDE_CODE_PROMPT_CACHE_TTL=5m claude -p`. This setting adds two things: it
applies to every `claude -p` run without changing how you start it, and it goes
back to the one-hour cache for a conversation once that conversation has paused
for more than five minutes.

**Keep idle conversations warm** (Settings, off by default) is for the windows
you type in. Claude Code's one-hour cache expires while you are away, and your
next message then pays to write the whole prompt again. While an open window is
idle, this re-sends the conversation's last request every 55 minutes, up to 8
times, asking for no output, so the cache stays. The requests use your own login
and are billed even if you never come back. They stop when the window closes, and
nothing is kept warm across a restart of the app.

Anthropic's [consumer terms](https://www.anthropic.com/legal/consumer-terms)
restrict automated requests that don't use an API key. Check with Anthropic
before you turn this on with a subscription login.

In live tests on an API key with the one-hour cache, on conversations below
200,000 tokens:

- After a break of about two hours, the first message cost 85% less on Sonnet
  5.5 and 86% less on Opus 5.6, with the two re-reads included.
- It helps most when you come back to ask about earlier material. If a lot of
  new work follows a break, a smaller conversation (`/compact`) can cost less.

It does nothing for a conversation that Claude Code compacts while idle. By
default that happens after about 54 minutes, from 200,000 tokens up, just before
the first re-read. `"idleCompaction": false` in Claude Code's `settings.json`
turns it off. Details are in
[issue #19](https://github.com/voitta-ai/voitta-desktop/issues/19).

## Setup

### 1. Install

Download `Voitta.Desktop-<version>.dmg` from the
[latest release](https://github.com/voitta-ai/voitta-desktop/releases/latest),
open it and drag **Voitta Desktop** to **Applications**. The build is signed
and notarized, and runs on Apple silicon with macOS 14 or later.

Launch it. A dog icon appears in your menu bar, both proxies start, and on
first launch the Settings window opens, where credentials and backends are
configured. Later, open Settings from the dog's menu. macOS hides menu bar
icons that don't fit (on a notched MacBook with a busy menu bar, the dog may
never be drawn). Launching Voitta Desktop again while it runs, from
Spotlight or Applications, also opens Settings.

<details>
<summary>Run from source instead</summary>

```bash
cd voitta-desktop
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env   # optional, see below
python app.py
```

On first start the app seeds `~/.voitta-desktop/apps.json` from the
environment, including a `.env` in the working directory. After that
`apps.json` wins; change settings in the Settings window. Key fields:

| Variable | What it is |
|---|---|
| `AZURE_TENANT_ID` | Microsoft Entra ID (Azure AD) tenant |
| `AZURE_CLIENT_ID` | Microsoft app registration client ID |
| `GOOGLE_CLIENT_ID` | Google OAuth2 client ID |
| `GOOGLE_CLIENT_SECRET` | Google OAuth2 client secret |
| `JIRA_URL` | e.g. `https://yourorg.atlassian.net` |
| `JIRA_EMAIL` | Your Jira account email |
| `JIRA_API_TOKEN` | Jira API token (create at https://id.atlassian.com/manage-profile/security/api-tokens) |

</details>

### 2. Configure Claude Code

Settings → **Actions** → **Configure Claude**. It sets up Claude Code for your
user (every project and window) in the three places Claude Code reads, and
shows what it will change before you click:

| What | Where | Value |
|---|---|---|
| LLM proxy | `~/.claude/settings.json` → `env.ANTHROPIC_BASE_URL` | `http://127.0.0.1:<LLM proxy port>` |
| MCP server | Claude Code's user MCP servers, `~/.claude.json` → `voitta` | `http://127.0.0.1:<MCP proxy port>/mcp`, with Voitta's header script |
| `/llm` mod | `claude plugin marketplace add` (the app's own copy; `update` once it is registered), then `claude plugin install voitta-llm@voitta` | `/llm`, `/voitta-store`, the `/mcp` tool popup |

The same tab has a **Washer** card: Install and Uninstall for `voitta-washer`, an extra mod from the
same marketplace that draws a washing machine by the prompt while Claude Code works. Installed, it
shows nothing until you type `/washer on` in Claude Code; `/washer off` hides it again, and the choice
holds for every window. Configure Claude does not install it.

Everything else in those files is kept. The MCP entry and the mod are changed
only through Claude Code's own CLI (`claude mcp add-json -s user`,
`claude plugin`). A previous `ANTHROPIC_BASE_URL` (a company gateway, say) is
kept behind Voitta as its upstream and restored by **Disconnect LLM proxy**.
Running it again repairs whatever has drifted (a changed port, a missing header
script). Claude Code windows that are already open switch to the LLM proxy
within seconds, mid-conversation; MCP tools and the mod reach them when they
are restarted. If `CLAUDE_CONFIG_DIR` is set, both files are in that folder
instead.

This is user-wide: while it is set, every Claude Code session in every project
goes through Voitta, and what those sessions send is kept under
`~/.voitta-desktop/`. Request logs and removed tool results last until Voitta
Desktop next starts. System prompts and tool definitions last longer: see
[Config storage](#config-storage).

With **As is**, Claude Code's own credentials (a subscription login, a gateway
token or an API key) travel with each request and are passed upstream
unchanged, so there is no API key to enter in Voitta Desktop. Other accounts
bring their own: see [LLM accounts](#4-llm-accounts-optional).

The MCP server gives Claude access to all mounted backends through one
endpoint. A fresh install has one backend, Enterprise Voitta MCP (`vim_*`),
which needs its bearer token in Settings → MCPs; until then the only tool is
`get_vt_object`. Add the others in Settings → MCPs:

| Tool prefix | Backend | What it does |
|---|---|---|
| `voitta_rag_*` | voitta.ai RAG | Search, memory, file retrieval across your indexed docs |
| `google_workspace_*` | Google Workspace | Gmail, Drive, Sheets, Docs, Calendar, Slides |
| `jira_*` | Jira Cloud | Issues, sprints, boards, comments |

By hand instead: `claude mcp add --transport http -s user voitta
http://127.0.0.1:18765/mcp`, and `"env": {"ANTHROPIC_BASE_URL":
"http://127.0.0.1:18900"}` in `~/.claude/settings.json`.

The **Actions** tab also holds the other one-off actions: install/update the
mod on its own, refresh MCP tools, reset the tool gate, show the log, stored
conversations.

### 3. Authenticate providers

After launching Voitta Desktop:

1. Click the dog icon in the menu bar
2. Click a provider (e.g. "Google") under the Auth section
3. Browser opens, sign in, authorize
4. Provider shows as connected (filled dot)

Tokens refresh automatically in the background. Click a connected provider again to sign out.

### 4. LLM accounts (optional)

Settings → **LLMs** adds accounts and sets the **default**; the menu bar's
**LLM ▸** submenu switches the default too. To pick an account per window,
install the `/llm` mod (Claude Code 2.1.287+) with Settings → Actions →
**Configure Claude**. Accounts live in `~/.voitta-desktop/llm/` (mode 0600).
See [A model account per window](#a-model-account-per-window).

### 5. Voitta Browser (optional)

Needs Chrome 125 or later and the packaged app, not a source run.

1. Open the dog menu → **Voitta Browser…**. It opens the Voitta Browser card in
   Settings → Actions. Press **Install**: it puts the extension's files in a
   folder, registers Voitta Desktop as the extension's native host and adds a
   **Voitta Browser** MCP server.
2. Restart Voitta Desktop so that it serves the new MCP server.
3. In Chrome, open `chrome://extensions` (the card has a button for it), switch
   on **Developer mode**, press **Load unpacked** and choose the folder the card
   shows (Cmd+Shift+G in the file chooser, then paste; **Copy path** copies it).
4. Press **Check again** on the card until it says **Ready**.

If the kvm.voitta.ai install of Voitta Browser already owns this Mac, remove
it first with `voitta-browser uninstall`. **Remove** on the same card undoes
the setup; remove the extension itself in `chrome://extensions`.

## Ports

| Port | Purpose | Configured via |
|---|---|---|
| 18900 | LLM reverse proxy (Anthropic API) | `LLM_PROXY_PORT` |
| 18765 | MCP auth proxy (FastMCP) | `MCP_PROXY_PORT` |
| 18766 | Google Workspace MCP subprocess | `GOOGLE_MCP_PORT` |
| 18767 | Jira MCP (mcp-atlassian) subprocess | `JIRA_MCP_PORT` |
| 53214 | OAuth2 redirect callback | `OAUTH_REDIRECT_PORT` |

Saved in `~/.voitta-desktop/apps.json` and editable in Settings. The
variables only seed a fresh config.

A port is never swapped for another one: Claude Code's settings and MCP entry
name these ports. If the LLM or MCP proxy port is in use (usually by another
copy of Voitta Desktop), the app says so and quits (exit code 2 from the
terminal); quit the other copy, or set a different port. A local MCP server
whose port someone else holds is not started, and Settings shows why; the
app only ever stops a process it launched itself.

## What you see in the menu bar

```
3 🐕
```

- Number = active conversations (hidden when there are none, dimmed while the
  LLM proxy isn't running)
- Dog = it's running

The optimizer's savings estimate is in Settings → Info.

Click the dog to expand:

```
── Auth ─────────────────────────────
MCP  http://127.0.0.1:18765/mcp
RAG (voitta.ai)
●  Google                       you@gmail.com
○  Microsoft                    Not connected
Jira
●  Jira Cloud                   PROJ (you@company.com)

── LLM Proxy ─────────────────────────
  http://127.0.0.1:18900
  Optimize context
  LLM Tools Status
  LLM: As is
  Reset tool gate

2 conversations
Stored conversations… (3)

About Voitta Desktop
Settings
Voitta Browser…
Help
Quit
```

**Optimize context** turns the [context optimizer](#context-optimizer) on and
off, and **LLM** sets the default account. Click **2 conversations** to open the
Session Explorer (see [See what Claude Code sends](#see-what-claude-code-sends)).
**Stored conversations…** opens the conversations kept with `/voitta-store`.

## Config storage

Everything lives under `~/.voitta-desktop/` (set `VOITTA_DESKTOP_HOME` to
move it, with the exception below):

- `apps.json` — OAuth apps, MCP servers, Jira credentials, proxy ports
- `logs/` — `desktop.log`, request JSONL, per-conversation dumps, `system_<hash>.json` system prompts, MCP subprocess logs
- `llm/` — LLM accounts and credentials, `/llm` window picks, open invites (mode 0600), `context/` (each window's system prompts and tool definitions) and `routes/` (the routing journal, one file per window, pruned at a start after 30 days)
- `conversations/` — conversations stored with `/voitta-store`, one folder each (mode 0600; never purged)
- `state/objects.db` — Removed tool results, images and calls, retrievable via `get_vt_object`
- `cache/tools/` — Cached MCP tool listings (resilience)
- `jira.env` — Auto-generated for the mcp-atlassian subprocess

The exception: the per-conversation dumps (`conv_*.json`) and the
rejected-request dumps (`fail_*.json`) are always written to
`~/.voitta-desktop/logs/`, whatever `VOITTA_DESKTOP_HOME` is. The deletion
described next looks only in the `logs/` of the home it runs with, so with
`VOITTA_DESKTOP_HOME` set those dumps stay until a restart without it.

Every restart deletes the previous runs' conversations: the request JSONL,
the per-conversation and rejected-request dumps, and the object store.
Claude Code's own transcripts are untouched. Nothing in Voitta Desktop deletes
the `system_<hash>.json` files; remove them by hand if you want them gone. In
`llm/context/`, a window's folder is removed at
a start only after 30 days with no new system prompt or tool list.

On first run, Voitta Desktop picks up config from the older
`~/.voitta_desktop/`, `~/.voitta_desktop_cache/` and `~/.voitta_auth/`
locations if they exist.

## MCP subprocess dependencies

The MCP auth proxy launches two optional subprocesses. These are only needed if you use the corresponding backends:

- **Google Workspace**: expects `google_workspace_mcp` at `~/DEVEL/google_workspace_mcp` (configurable via `GOOGLE_MCP_DIR`)
- **Jira**: uses `mcp-atlassian` via `uvx`, which fetches it on first run (needs `uv`)

If a subprocess directory doesn't exist, that backend is not started, and the
log says why.

## Linux

Voitta Desktop runs on Linux from a source checkout, with the same proxies and
LLM accounts as on macOS. There is no menu bar and no Settings window: settings
live in `~/.voitta-desktop/apps.json` (edit it by hand, then restart), and the
LLM accounts page is a web page at `http://127.0.0.1:18900/_voitta/llm/`.

```bash
cd voitta-desktop
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt     # the macOS-only packages are skipped
.venv/bin/python app.py --configure-claude     # Claude Code → this app (once)
.venv/bin/python app.py                        # the terminal UI
.venv/bin/python app.py --headless             # or no UI, e.g. as a service
```

`--configure-claude` does what Settings → Actions → Configure Claude does on
macOS (the LLM proxy in `~/.claude/settings.json`, the `voitta` MCP entry, the
`/llm` mod) and prints each step; it needs the `claude` command for the last
two. In the terminal UI, Ctrl+D does the same, or disconnects.

As a systemd user service:

```ini
# ~/.config/systemd/user/voitta-desktop.service
[Service]
WorkingDirectory=%h/voitta-desktop
ExecStart=%h/voitta-desktop/.venv/bin/python app.py --headless
Restart=on-failure
RestartPreventExitStatus=2      # a busy port: restarting won't help

[Install]
WantedBy=default.target
```

Not available on Linux yet:

- **MCP servers that need a sign-in** (auth type `oauth_app`, such as Google
  Workspace, or the legacy RAG sign-in): the sign-in is a macOS window, so
  they are not mounted, and the log says so. Bearer, API-key and no-auth
  servers work, including local ones started with `uv`/`uvx`.
- **Voitta Browser.**
- **A package** (`.deb`, AppImage): run from the checkout.

## License

GNU AGPLv3
