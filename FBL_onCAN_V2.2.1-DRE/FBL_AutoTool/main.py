"""Entry point for standalone ZCU FBL AutoTool."""
from __future__ import annotations

import os
import sys

# Ensure FBL_AutoTool directory is importable whether run as script, module, or PyInstaller EXE
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from app_gui import launch_gui  # noqa: E402


if __name__ == "__main__":
    launch_gui()
