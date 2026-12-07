#!/usr/bin/env python3
"""CLI wrapper for capturing database snapshots safely."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine" / "database-comparator"))

from compare_database import main  # noqa: E402


_SUBCOMMANDS = {
    "snapshot-sqlite",
    "snapshot-pgsql",
    "snapshot-mysql",
    "parse-ddl",
    "compare-schemas",
    "compare-deltas",
    "compare-all",
    "compare-migrations",
    "compare-applied-migrations",
    "compare-stream",
    "etl-sync",
}

if __name__ == "__main__":
    argv = list(sys.argv[1:])
    if argv and (argv[0] in _SUBCOMMANDS or argv[0] in ("-h", "--help")):
        sys.exit(main(argv))
    sys.exit(main(["snapshot-sqlite", *argv]))
