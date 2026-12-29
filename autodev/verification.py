"""Policy for preserving existing tests and comparing default CTest runs."""

import re
import shlex
from collections import Counter
from pathlib import PurePosixPath

from .state import CommandResult


def cmake_verify(source: str = ".") -> str:
    if source.startswith("-"):
        source = "./" + source
    return (
        f"cmake -S {shlex.quote(source)} -B /tmp/autodev-build && cmake --build /tmp/autodev-build && "
        "ctest --test-dir /tmp/autodev-build --output-on-failure --no-tests=error"
    )


CMAKE_VERIFY = cmake_verify()
_TEST_DIRS = {"tests", "test", "spec", "specs", "__tests__"}
_TEST_STEM = re.compile(r"(^|[._-])(tests?|spec)([._-]|$)")
_TEST_MACRO = re.compile(r"^[ \t]*(?:TEST|TEST_F|TEST_P|TEST_CASE|BOOST_AUTO_TEST_CASE)\s*\(", re.M)
_REGISTRATION = re.compile(
    r"^[ \t]*(?:enable_testing|add_test|gtest_add_tests|gtest_discover_tests|catch_discover_tests)"
    r"\s*\([^)]*\)", re.I | re.M,
)
_OVERRIDE = re.compile(
    r"\b(?:DISABLED|WILL_FAIL|SKIP_RETURN_CODE|SKIP_REGULAR_EXPRESSION|PASS_REGULAR_EXPRESSION)\b"
    r"|\bBUILD_TESTING\s+(?:OFF|FALSE|0)\b", re.I,
)


def protect_tests(name: str, original: str | None, content: str) -> None:
    """Protect conventional test sources, while allowing new tests and build targets."""
    if original is None:
        return
    path = PurePosixPath(name.casefold())
    if path.name == "cmakelists.txt" or path.suffix == ".cmake":
        if (Counter(_REGISTRATION.findall(original)) - Counter(_REGISTRATION.findall(content))
                or Counter(_OVERRIDE.findall(content)) - Counter(_OVERRIDE.findall(original))):
            raise ValueError("Preserve existing test registrations and do not add CTest skip or override rules.")
    elif (_TEST_DIRS.intersection(path.parts[:-1]) or _TEST_STEM.search(path.stem)
          or path.name in {"conftest.py", "pytest.ini"}
          or (path.suffix in {".cpp", ".cc", ".cxx", ".hpp"} and _TEST_MACRO.search(original))):
        raise ValueError(f"Existing test file {name} is protected. Fix the implementation or add a new test file.")


_SUMMARY = re.compile(r"^[ \t]*(\d+)% tests passed, (\d+) tests failed out of (\d+)[ \t\r]*$", re.M)
_CASE = re.compile(
    r"^[ \t]*\d+/\d+[ \t]+Test[ \t]+#\d+:[ \t]+(.+?)[ \t]+\.{2,}[ \t]*"
    r"(?:\*{3})?(Passed|Failed|Skipped|Not Run|Exception|Timeout)\b", re.M,
)


def _last_summary(output: str) -> re.Match | None:
    summaries = list(_SUMMARY.finditer(output))
    return summaries[-1] if summaries else None


def ctest_summary(output: str) -> str:
    summary = _last_summary(output)
    return summary[0].strip() if summary else ""


def ctest_problem(candidate: CommandResult, baseline: CommandResult | None = None) -> str:
    """Return a reason to reject an otherwise successful default CMake verification."""
    summary = _last_summary(candidate.stdout)
    if not summary:
        return "CTest did not report a test count. Ensure the fixed command runs CTest."
    percent, failures, total = map(int, summary.groups())
    if not total or failures or percent != 100:
        return "CTest must run a non-empty suite with no failing tests."
    current = dict(_CASE.findall(candidate.stdout))
    passed = {name for name, status in current.items() if status == "Passed"}
    if not passed:
        return "CTest did not execute any passing tests. Check for skipped or disabled tests."
    if baseline:
        original = dict(_CASE.findall(baseline.stdout))
        required = {name for name, status in original.items() if status not in {"Skipped", "Not Run"}}
        # The Docker runner keeps the head and tail of large output. Compare names only
        # when the candidate inventory is complete, and always compare the summary count.
        lost = required - passed if len(current) >= total else required.intersection(current) - passed
        if lost:
            return "CTest lost or skipped existing tests: " + ", ".join(sorted(lost))[:500]
        before = _last_summary(baseline.stdout)
        if before and total < int(before[3]):
            return f"CTest test count decreased from {before[3]} to {total}."
    return ""
