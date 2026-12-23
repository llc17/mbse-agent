"""V14 ported & Section-8-upgraded engineering chain (independent copy in week15).

D:\\mbse\\week14 (V13 baseline) is strictly read-only and never imported here.
"""

from __future__ import annotations

from pathlib import Path

V14_ROOT = Path(__file__).resolve().parent.parent
V14_MODULES_DIR = V14_ROOT / "modules"

__all__ = ["V14_ROOT", "V14_MODULES_DIR"]
