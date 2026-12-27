"""Ensure src/ is importable across pytest 6.x through 8.x."""
from __future__ import annotations

from pathlib import Path
import sys

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
