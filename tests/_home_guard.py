"""Stop the test suite from writing anywhere in the developer's real home folder.

conftest.py points the app at a throwaway folder, but only for code that reads
the path after conftest ran. On 2026-12-07 a pytest plugin passed with ``-p``
imported the app first, so ``paths.ROOT`` was the real ``~/.voitta-desktop``,
and tests that save settings replaced the real apps.json with defaults (MCP
servers and their API keys gone).

This guard does not depend on import order. It is a Python audit hook: every
file write the process makes (open for writing, rename, delete, mkdir,
rmtree, copy, a SQLite database) is checked at the moment it happens, and
one aimed inside the real home folder is refused with PermissionError, unless
it is inside an allowed folder (the repo checkout). Refused writes are also
kept in ``BLOCKED``, so a test that swallows the error still fails the run.

Python child processes get the same guard through a sitecustomize put on
their PYTHONPATH (see ``child_env``). Non-Python children (the `claude` CLI)
are not covered by this; conftest points them at a throwaway config instead.
"""

from __future__ import annotations

import json
import os
import pwd
import sys
import threading

ENV_VAR = "VOITTA_TEST_HOME_GUARD"
BLOCKED: list[tuple[str, str]] = []

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_EVENTS_PATH_ARGS = {
    # event: indexes of the path arguments it writes
    "os.rename": (0, 1), "os.replace": (0, 1), "os.remove": (0,), "os.rmdir": (0,),
    "os.mkdir": (0,), "os.truncate": (0,), "os.link": (1,), "os.symlink": (1,),
    "os.chmod": (0,), "os.chown": (0,), "shutil.rmtree": (0,), "shutil.copyfile": (1,),
    "shutil.copytree": (1,), "shutil.move": (0, 1), "sqlite3.connect": (0,),
}

_state = threading.local()


def real_home() -> str:
    """The account's home folder, from the user database (not $HOME, which a test may change)."""
    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


def _norm(p) -> str | None:
    if isinstance(p, int) or p is None:
        return None                       # a file descriptor: already opened, already checked
    try:
        p = os.fsdecode(os.fspath(p))
    except TypeError:
        return None
    if p in (":memory:", "") or p.startswith("file::memory:"):
        return None
    if p.startswith("file:"):             # sqlite URI
        p = p[5:].split("?", 1)[0]
    return os.path.realpath(os.path.abspath(p))


def install(protected: list[str], allowed: list[str]) -> None:
    protected = [os.path.realpath(p) for p in protected]
    allowed = [os.path.realpath(p) for p in allowed]

    def inside(path: str, root: str) -> bool:
        return path == root or path.startswith(root + os.sep)

    def check(event: str, raw) -> None:
        path = _norm(raw)
        # Python's own bytecode cache (the __pycache__ folder and the .pyc files
        # in it) is not the app's data; a venv in the home folder writes there.
        if path is None or "/__pycache__/" in path or path.endswith("/__pycache__"):
            return
        if any(inside(path, r) for r in protected) and not any(inside(path, a) for a in allowed):
            BLOCKED.append((event, path))
            raise PermissionError(f"test run tried to write the real home folder ({event}): {path}")

    def hook(event: str, args: tuple) -> None:
        if getattr(_state, "busy", False):
            return
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                     (isinstance(flags, int) and flags & _WRITE_FLAGS)
            if not writes:
                return
            idx, values = ("open",), (path,)
        elif event in _EVENTS_PATH_ARGS:
            idx, values = (event,), tuple(args[i] for i in _EVENTS_PATH_ARGS[event] if i < len(args))
        else:
            return
        _state.busy = True
        try:
            for v in values:
                check(idx[0], v)
        finally:
            _state.busy = False

    sys.addaudithook(hook)


def app_modules_loaded(repo: str) -> list[str]:
    """Modules from the app's source tree (not tests/, not .venv/) already imported."""
    repo = os.path.realpath(repo)
    skip = (os.path.join(repo, "tests") + os.sep, os.path.join(repo, ".venv") + os.sep)
    out = []
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        f = os.path.realpath(f)
        if f.startswith(repo + os.sep) and not f.startswith(skip):
            out.append(name)
    return out


def child_env(guard_dir: str, protected: list[str], allowed: list[str]) -> dict:
    """Environment that installs the same guard in Python child processes."""
    os.makedirs(guard_dir, exist_ok=True)
    here = os.path.abspath(__file__)
    with open(os.path.join(guard_dir, "sitecustomize.py"), "w") as f:
        f.write(
            "import importlib.util as _u\n"
            f"_s = _u.spec_from_file_location('_voitta_home_guard', {here!r})\n"
            "_m = _u.module_from_spec(_s); _s.loader.exec_module(_m)\n"
            "_m.install_from_env()\n")
    path = os.environ.get("PYTHONPATH")
    return {ENV_VAR: json.dumps({"protected": protected, "allowed": allowed}),
            "PYTHONPATH": guard_dir + (os.pathsep + path if path else "")}


def install_from_env() -> None:
    cfg = os.environ.get(ENV_VAR)
    if cfg:
        cfg = json.loads(cfg)
        install(cfg["protected"], cfg["allowed"])
