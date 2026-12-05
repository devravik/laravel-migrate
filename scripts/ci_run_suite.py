#!/usr/bin/env python3
"""M58: Structured unittest CI runner with explicit passed/failed/skipped reporting and --fail-on-skip enforcement."""

from __future__ import annotations

import argparse
import os
import sys
import unittest
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unittest targets and enforce zero unexpected skips in CI.")
    parser.add_argument("--fail-on-skip", action="store_true", help="Fail if any executed test is skipped.")
    parser.add_argument("--job-name", default="ci-suite", help="Label for CI step summary.")
    parser.add_argument("targets", nargs="*", help="Optional dotted unittest module/class/test targets (default: discover tests).")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    tests_dir = repo_root / "tests"
    for p in (str(repo_root), str(tests_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)
    loader = unittest.TestLoader()
    if args.targets:
        suite = loader.loadTestsFromNames(args.targets)
    else:
        suite = loader.discover(str(tests_dir), pattern="test_*.py", top_level_dir=str(tests_dir))

    runner = unittest.TextTestRunner(verbosity=2, stream=sys.stdout)
    result = runner.run(suite)

    total = result.testsRun
    failed = len(result.failures)
    errored = len(result.errors)
    skipped = len(result.skipped)
    passed = max(0, total - failed - errored - skipped)

    print(
        f"\n[CI SUMMARY:{args.job_name}] total={total} passed={passed} failed={failed} errors={errored} skipped={skipped}"
    )
    if skipped > 0:
        print("Skipped tests:")
        for test_case, reason in result.skipped:
            print(f"  - {test_case.id()}: {reason}")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_file:
        lines = [
            f"### {args.job_name}",
            "| Metric | Count |",
            "| :--- | ---: |",
            f"| Total | {total} |",
            f"| Passed | {passed} |",
            f"| Failed | {failed} |",
            f"| Errors | {errored} |",
            f"| Skipped | {skipped} |",
            "",
        ]
        if result.skipped:
            lines.append("**Skipped Cases:**")
            for tc, reason in result.skipped:
                lines.append(f"- `{tc.id()}`: {reason}")
            lines.append("")
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    if not result.wasSuccessful():
        return 1
    if args.fail_on_skip and skipped > 0:
        print(f"ERROR: --fail-on-skip rejected {skipped} skipped test(s) in {args.job_name}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
