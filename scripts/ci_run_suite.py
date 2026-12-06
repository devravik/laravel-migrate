#!/usr/bin/env python3
"""M58/M67: Structured unittest CI runner with per-suite counts, filtering, and --fail-on-skip enforcement."""

from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import unittest
from pathlib import Path


def _iter_tests(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_tests(item)
        else:
            yield item


def _matches_exclude(test_id: str, patterns: list[str]) -> bool:
    for raw in patterns:
        pat = raw.strip()
        if not pat:
            continue
        norm = pat[6:] if pat.startswith("tests.") else pat
        if "*" in norm or "?" in norm:
            if (
                fnmatch.fnmatchcase(test_id, pat)
                or fnmatch.fnmatchcase(test_id, norm)
                or fnmatch.fnmatchcase(test_id.split(".", 1)[0], norm)
            ):
                return True
        if (
            test_id == pat
            or test_id == norm
            or test_id.startswith(f"{pat}.")
            or test_id.startswith(f"{norm}.")
        ):
            return True
    return False


class _SuiteTrackingResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions, verbosity):
        super().__init__(stream, descriptions, verbosity)
        self.per_suite: dict[str, dict[str, int]] = {}

    def _bucket(self, test: unittest.TestCase) -> dict[str, int]:
        parts = test.id().split(".")
        suite_name = parts[1] if parts[0] == "tests" and len(parts) > 1 else parts[0]
        return self.per_suite.setdefault(
            suite_name, {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0}
        )

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._bucket(test)["total"] += 1

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._bucket(test)["passed"] += 1

    def addFailure(self, test: unittest.TestCase, err) -> None:
        super().addFailure(test, err)
        self._bucket(test)["failed"] += 1

    def addError(self, test: unittest.TestCase, err) -> None:
        super().addError(test, err)
        self._bucket(test)["errors"] += 1

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._bucket(test)["skipped"] += 1

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._bucket(test)["failed"] += 1


class _TrackingRunner(unittest.TextTestRunner):
    resultclass = _SuiteTrackingResult


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unittest targets and enforce zero unexpected skips in CI.")
    parser.add_argument("--fail-on-skip", action="store_true", help="Fail if any executed test is skipped.")
    parser.add_argument("--job-name", default="ci-suite", help="Label for CI step summary.")
    parser.add_argument(
        "--exclude-tests",
        nargs="*",
        default=[],
        help="Dotted module/class/method test prefixes to exclude (e.g. live-service suites covered by dedicated CI jobs).",
    )
    parser.add_argument("targets", nargs="*", help="Optional dotted unittest module/class/test targets (default: discover tests).")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    tests_dir = repo_root / "tests"
    for p in (str(repo_root), str(tests_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)
    loader = unittest.TestLoader()
    if args.targets:
        loaded = loader.loadTestsFromNames(args.targets)
    else:
        loaded = loader.discover(str(tests_dir), pattern="test_*.py", top_level_dir=str(tests_dir))

    excluded_count = 0
    if args.exclude_tests:
        filtered = unittest.TestSuite()
        for tc in _iter_tests(loaded):
            if _matches_exclude(tc.id(), args.exclude_tests):
                excluded_count += 1
            else:
                filtered.addTest(tc)
        suite = filtered
    else:
        suite = loaded

    runner = _TrackingRunner(verbosity=2, stream=sys.stdout)
    result = runner.run(suite)
    assert isinstance(result, _SuiteTrackingResult)

    total = result.testsRun
    failed = len(result.failures)
    errored = len(result.errors)
    skipped = len(result.skipped)
    passed = max(0, total - failed - errored - skipped)

    print(
        f"\n[CI SUMMARY:{args.job_name}] total={total} passed={passed} failed={failed} errors={errored} skipped={skipped} excluded={excluded_count}"
    )
    print("Per-suite counts:")
    for sname in sorted(result.per_suite):
        sc = result.per_suite[sname]
        print(
            f"  - {sname}: total={sc['total']} passed={sc['passed']} failed={sc['failed']} errors={sc['errors']} skipped={sc['skipped']}"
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
            f"| Excluded (other CI jobs) | {excluded_count} |",
            "",
            "#### Per-Suite Test Counts",
            "| Suite | Total | Passed | Failed | Errors | Skipped |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for sname in sorted(result.per_suite):
            sc = result.per_suite[sname]
            lines.append(
                f"| `{sname}` | {sc['total']} | {sc['passed']} | {sc['failed']} | {sc['errors']} | {sc['skipped']} |"
            )
        lines.append("")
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
