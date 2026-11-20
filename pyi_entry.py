"""PyInstaller entry point for AISHA desktop client.

Adds src/ to sys.path so aisha package imports work correctly
when run as a bundled executable.
"""

import sys
from pathlib import Path

# Add src/ to path so 'import aisha' works as a top-level package
_src = Path(__file__).resolve().parent / "src"
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))

from aisha.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
