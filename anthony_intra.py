"""Entry point for the standalone Anthony Intra app (the layers/profiles + 3D
window). Built into a single .exe with PyInstaller (anthony_intra.spec).

A .kaboom project passed by Windows (double-click) is opened on startup.
"""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> None:
    import app as web_app
    args = ["anthony_intra", "--calques"]
    for arg in sys.argv[1:]:
        if arg.lower().endswith((".kaboom", ".json")) and Path(arg).exists():
            args += ["--open", str(Path(arg).resolve())]
            break
    raise SystemExit(web_app.main(args))


if __name__ == "__main__":
    main()
