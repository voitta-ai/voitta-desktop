"""What the Voitta Browser… window shows and does: the state of Voitta Browser on this Mac, Install and Remove.

No AppKit here (Settings → Actions draws it: ui/actions.py, ui/settings.js), so all of it is tested directly. Every state is one of the states
below, with a message that says what to do; nothing is repaired without the person pressing a button.

  source       Voitta Desktop runs from source: Chrome cannot start it as the host
  other_owner  the kvm.voitta.ai install owns this Mac: remove it first (`voitta-browser uninstall`)
  other_app    set up for another copy of Voitta Desktop: Install sets it up for this one
  not_set_up   nothing installed: Install
  no_extension set up, but Chrome has not connected: load the extension folder in chrome://extensions
  old_host     Chrome's running host is not this app (it started before Install): restart Chrome
  wrong_build  Chrome runs another extension build than this app ships: reload it in chrome://extensions
  no_entry     no MCP Servers entry of kind voitta_browser: Settings → MCP Servers (Install adds one)
  ready        connected, this app's host and build
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import browser

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "voitta-browser"


@dataclass
class State:
    code: str
    message: str
    can_install: bool = False
    can_remove: bool = False
    folder: str = ""                       # the extension folder, to load in chrome://extensions
    ships: str = ""                        # the extension build this app ships
    chrome: list[dict] = field(default_factory=list)   # connected profiles: label, browser, build, host

    def to_json(self) -> dict:
        return asdict(self)


def shipped() -> tuple[dict, Path]:
    """(latest.json, the extension zip) of the release this app was built with."""
    rel = json.loads((VENDOR / "latest.json").read_text())
    return rel, VENDOR / rel["extension"]["file"]


def entry(mcp_servers: list[dict]) -> dict | None:
    found = [s for s in mcp_servers if s.get("kind") == browser.KIND]
    return found[0] if found else None


def state(app: Path | None, mcp_servers: list[dict]) -> State:
    from voitta_browser import install as vb
    from voitta_browser import release
    from voitta_browser.link import profiles
    rel, _ = shipped()
    folder = str(release.extension_dir())
    base = dict(folder=folder, ships=rel["version"])
    if app is None:
        return State("source", browser.setup_problem(None), **base)
    owner = vb.owner()
    if owner and owner["by"] != vb.OWNER_DESKTOP:
        return State("other_owner", browser.setup_problem(app), **base)
    if owner is None:
        return State("not_set_up", "Voitta Browser is not set up on this Mac. Install puts the extension's files in "
                     "a folder, registers this app with Chrome, and adds the MCP Servers entry.", can_install=True,
                     **base)
    problem = browser.setup_problem(app)
    if problem:
        code = "other_app" if Path(owner.get("app", "")) != app else "not_set_up"
        return State(code, problem, can_install=True, can_remove=True, **base)
    connected = [dict(label=p.label, browser=p.browser, build=p.extension_version, host=p.host_exe)
                 for p in profiles()]
    base["chrome"] = connected
    if not connected:
        return State("no_extension", "Set up, but no Chrome has connected. In Chrome: open chrome://extensions, switch "
                     "on Developer mode, press Load unpacked and choose the folder below (Cmd+Shift+G, paste).",
                     can_install=True, can_remove=True, **base)
    exe = str(app / "Contents" / "MacOS" / app.stem)
    if any(c["host"] != exe for c in connected):
        return State("old_host", "Chrome is still running the host it started before Install. Quit Chrome and open "
                     "it again.", can_install=True, can_remove=True, **base)
    if any(c["build"] != rel["version"] for c in connected):
        builds = ", ".join(sorted({c["build"] or "?" for c in connected}))
        return State("wrong_build", f"Chrome runs extension build {builds}; this app ships {rel['version']}. In "
                     "chrome://extensions, press the reload arrow on Voitta Browser (or remove it and Load unpacked "
                     "the folder below).", can_install=True, can_remove=True, **base)
    if entry(mcp_servers) is None:
        return State("no_entry", "Chrome is connected, but no MCP Servers entry serves the browser tools: Install "
                     "adds it (or Settings → MCP Servers → kind Voitta Browser).", can_install=True, can_remove=True,
                     **base)
    return State("ready", f"Ready: Claude Code windows reach this Chrome through Voitta Desktop (build {rel['version']}).",
                 can_install=True, can_remove=True, **base)


def install(app: Path, mcp_servers: list[dict]) -> tuple[list[dict], list[str]]:
    """Install: the shipped extension into its folder, this app as Chrome's host, and an MCP Servers entry if there
    is none. Returns (the new mcp_servers, what was done). Raises OwnerConflict (another owner) or ReleaseError (a
    damaged shipped release) before changing anything."""
    from voitta_browser import install as vb
    from voitta_browser import release
    import hashlib
    vb.check_owner(vb.OWNER_DESKTOP)
    rel, zip_path = shipped()
    data = zip_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != rel["extension"]["sha256"]:
        raise release.ReleaseError(f"{zip_path.name} in this app does not match its checksum: reinstall Voitta Desktop")
    done = []
    manifest = release.install_extension(data, rel["version"])
    done.append(f"extension build {manifest['version']} in {release.extension_dir()}")
    for f in browser.install_native_host(app):
        done.append(f"Chrome runs {app.name} as Voitta Browser's host ({f})")
    servers = list(mcp_servers)
    if entry(servers) is None:
        servers.append({"id": str(uuid.uuid4()), "name": "Voitta Browser", "prefix": "Val",
                        "description": "Your Chrome, through the Voitta Browser extension (one agent per Claude Code "
                                       "window)", "kind": browser.KIND})
        done.append("MCP Servers entry \"Voitta Browser\" (prefix Val); restart Voitta Desktop to serve it")
    return servers, done


def remove(mcp_servers: list[dict]) -> tuple[list[dict], list[str]]:
    """Remove: Chrome's registration, the extension's folder and the MCP Servers entry. The extension itself stays in
    Chrome until it is removed in chrome://extensions. Raises OwnerConflict when the kvm.voitta.ai install owns it."""
    from voitta_browser import install as vb
    from voitta_browser import release
    import shutil
    done = [f"Chrome's registration: {f}" for f in vb.uninstall(by=vb.OWNER_DESKTOP)]
    folder = release.extension_dir()
    if folder.exists():
        shutil.rmtree(folder)
        done.append(f"the extension's files ({folder}); remove Voitta Browser in chrome://extensions too")
    servers = [s for s in mcp_servers if s.get("kind") != browser.KIND]
    if len(servers) != len(mcp_servers):
        done.append("the MCP Servers entry; restart Voitta Desktop")
    return servers, done
