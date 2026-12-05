#!/usr/bin/env python3
"""CLI wrapper for M3 differential contract replay."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine" / "differential-runner"))

from runner import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main())
