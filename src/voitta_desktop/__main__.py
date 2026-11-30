"""Briefcase entry shim — runs app.main().

Briefcase's macOS template launches the app via `python -m voitta_desktop`,
so we need a __main__.py inside this package. Both the bundled run and the
terminal-dev run land in the same `app.main()`, keeping behavior identical.

The bundled .app stages every source listed in pyproject.toml's
`[tool.briefcase.app.voitta_desktop].sources` into Contents/Resources/app/,
so app.py and its sibling packages (auth, mcpproxy, …) are already on the
default sys.path. No path manipulation needed.

One exception: `--browser-host`. Chrome starts a "native messaging host" for
the Voitta Browser extension and talks to it on stdin/stdout. The bundle has
no separate Python executable, so that host is this same binary with the
flag: it runs Voitta Browser's native host and never loads the app (no tray,
no logging setup, nothing on stdout but the host's own frames).
"""
import sys

HOST_FLAG = "--browser-host"


def _browser_host() -> None:
    # Chrome passes the calling extension's origin as the first argument;
    # the host expects it there, so the flag is taken out first.
    sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != HOST_FLAG]
    from voitta_browser.native_host import main as host_main
    host_main()


if __name__ == "__main__":
    if HOST_FLAG in sys.argv[1:]:
        _browser_host()
    else:
        from app import main
        main()
