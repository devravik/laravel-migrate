#!/usr/bin/env python3
"""CLI wrapper for capturing database snapshots safely."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine" / "database-comparator"))

from compare_database import main  # noqa: E402


if __name__ == "__main__":
    sys.exit(main(["snapshot-sqlite", *sys.argv[1:]]))
