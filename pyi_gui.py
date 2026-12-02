"""PyInstaller GUI entry point for AISHA.

Double-clicking AISHA-GUI.exe starts the local server (background) and
opens the native desktop window (Edge --app mode). No console window.

Any argument list is passed through to the CLI; with no arguments the
equivalent of `aisha serve --desktop` runs. Fatal errors are written to
%TEMP%\\aisha-gui.log since there is no console to show them on.
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

# Add src/ to path so 'import aisha' works when running from source too
_src = Path(__file__).resolve().parent / "src"
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))


def _log_path() -> Path:
    base = os.environ.get("TEMP") or os.environ.get("TMP") or "."
    return Path(base) / "aisha-gui.log"


def _fail(exc: BaseException) -> int:
    try:
        with _log_path().open("a", encoding="utf-8") as fh:
            fh.write("=" * 60 + "\n")
            fh.write(traceback.format_exc())
    except OSError:
        pass
    return 1


def main() -> int:
    args = sys.argv[1:]
    # no args (or only flags) → open desktop window
    if not args or args[0].startswith("-"):
        args = ["desktop", *args]
    try:
        from aisha.cli import main as cli_main
        return int(cli_main(args) or 0)
    except SystemExit as exc:                 # argparse / clean exit
        return int(exc.code or 0)
    except BaseException as exc:              # noqa: BLE001 — log everything
        return _fail(exc)


if __name__ == "__main__":
    raise SystemExit(main())
