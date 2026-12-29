"""Preserve the project's existing tests and check automatically selected suites."""

import configparser
import re
import shlex
import tomllib
from collections import Counter
from pathlib import PurePosixPath
from typing import Literal

from .privacy import redact
from .state import CommandResult

CTEST_COMMAND = "ctest --test-dir /tmp/autodev-build --output-on-failure --no-tests=error"
Suite = Literal["CTest", "pytest"]
PYTEST_FILES = {"pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
_PYTEST_INI = {"setup.cfg": "tool:pytest", "tox.ini": "pytest"}
PYTEST_SHARED_FILES = {"pyproject.toml", *_PYTEST_INI}


def pytest_settings(name: str, content: str) -> object:
    """Read just the pytest section of shared project metadata, without interpolation."""
    try:
        if name == "pyproject.toml":
            tool = tomllib.loads(content).get("tool")
            return tool.get("pytest") if isinstance(tool, dict) else None
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(content)
        section = _PYTEST_INI[name]
        return dict(parser[section]) if section in parser else None
    except (configparser.Error, ValueError, RecursionError):
        return None


def cmake_verify(source: str = ".") -> str:
    if source.startswith("-"):
        source = "./" + source
    return (f"cmake -S {shlex.quote(source)} -B /tmp/autodev-build && "
            f"cmake --build /tmp/autodev-build && {CTEST_COMMAND}")


CMAKE_VERIFY = cmake_verify()
_PYTEST_DEFAULT = "python -m pytest --color=no"
PYTEST_VERIFY = _PYTEST_DEFAULT + " -rfEp"  # Include passed node IDs in the short test summary.
BUILTIN_SUITES: dict[str, Suite] = {CMAKE_VERIFY: "CTest", PYTEST_VERIFY: "pytest", _PYTEST_DEFAULT: "pytest"}
_TEST_DIRS = {"tests", "test", "spec", "specs", "__tests__"}
_CPP_SUFFIXES = {".c", ".cpp", ".cc", ".cxx", ".hpp", ".h", ".hxx", ".hh", ".ipp"}
_TEST_STEM = re.compile(r"(^|[._-])(tests?|spec)([._-]|$)")
_TEST_MACRO = re.compile(
    r"^[ \t]*(?:TEST|TEST_F|TEST_P|TYPED_TEST|TYPED_TEST_P|TEST_CASE|BOOST_AUTO_TEST_CASE)\s*\(", re.M,
)
# Output assertions and command arguments can contain quoted parentheses.
_CMAKE_ARGS = r'(?:[^)"\\]|\\.|"(?:[^"\\]|\\.)*")*'
_REGISTRATION = re.compile(
    r"^[ \t]*(?:(?:enable_testing|add_test|gtest_add_tests|gtest_discover_tests|catch_discover_tests"
    r"|set_tests_properties)\s*\(|set_property\s*\(\s*TEST\b)" + _CMAKE_ARGS + r"\)", re.I | re.M,
)
_OVERRIDE = re.compile(
    r"\b(?:DISABLED|WILL_FAIL|SKIP_RETURN_CODE|SKIP_REGULAR_EXPRESSION|PASS_REGULAR_EXPRESSION)\b"
    r"|\bBUILD_TESTING\s+(?:OFF|FALSE|0)\b", re.I,
)
_SOURCES = re.compile(r"^[ \t]*(?:add_executable|target_sources)\s*\((" + _CMAKE_ARGS + r")\)", re.I | re.M)
_DEFINITIONS = re.compile(r"^[ \t]*(add|target)_compile_definitions\s*\((" + _CMAKE_ARGS + r")\)", re.I | re.M)


def _disabled_assertions(content: str, cmake: bool) -> Counter[str]:
    """NDEBUG can make a failing assertion test pass without exercising the implementation."""
    if not cmake:
        return Counter(re.findall(r"^[ \t]*#[ \t]*define[ \t]+(NDEBUG)\b", content, re.M))
    code = re.sub(r"#[^\n]*", "", content)
    flags = Counter(re.findall(r"[-/]D[ \t]*(NDEBUG)\b", code))
    for kind, args in _DEFINITIONS.findall(code):
        if re.search(r"\bNDEBUG\b", args):
            target = args.split()[0] if kind.lower() == "target" else "*"
            flags[target] += 1
    return flags


def _test_inputs(cmake: str) -> set[tuple[str, str]]:
    """Catch source substitutions even when a CTest name and command stay unchanged."""
    registrations = "\n".join(_REGISTRATION.findall(cmake))
    names = set(re.findall(r"[\w+.-]+", registrations))
    inputs = set()
    for definition in _SOURCES.findall(cmake):
        words = re.findall(r'"[^"]*"|[^\s"]+', re.sub(r"#[^\n]*", "", definition))
        if not words:
            continue
        target = words[0].strip('"')
        if target in names or _TEST_STEM.search(target.casefold()):
            inputs.update((target, word.strip('"')) for word in words[1:] if word not in {
                "PRIVATE", "PUBLIC", "INTERFACE", "WIN32", "MACOSX_BUNDLE", "EXCLUDE_FROM_ALL",
            })
    return inputs


def _test_source(name: str, path: PurePosixPath, original: str) -> bool:
    stem = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", PurePosixPath(name).stem).casefold()
    if _TEST_DIRS.intersection(path.parts[:-1]) or _TEST_STEM.search(stem):
        return True
    if path.suffix not in _CPP_SUFFIXES:
        return False
    # Small C++ suites often use a table of inputs and expectations in an ordinary main.cpp.
    return bool(_TEST_MACRO.search(original) or (
        re.search(r"\b(?:int|auto)\s+main\s*\(", original)
        and re.search(r"\b(?:cases|test_cases|testCases|TestCase)\b", original)
        and re.search(r"\bexpected\b", original)
    ))


def protect_tests(name: str, original: str | None, content: str) -> None:
    """Protect conventional test sources, while allowing new tests and build targets."""
    path = PurePosixPath(name.casefold())
    # A new configuration can silently exclude a pre-existing test directory.
    if path.name == "conftest.py" or path.name in PYTEST_FILES or (path.name in PYTEST_SHARED_FILES and
            pytest_settings(path.name, original or "") != pytest_settings(path.name, content)):
        raise ValueError("Preserve the project's pytest settings. Add tests in a separate test file.")
    cmake = path.name == "cmakelists.txt" or path.suffix == ".cmake"
    if "NDEBUG" in content and (cmake or path.suffix in _CPP_SUFFIXES):
        if _disabled_assertions(content, cmake) - _disabled_assertions(original or "", cmake):
            raise ValueError("Preserve test assertions. Do not define NDEBUG to disable them.")
    if original is None:
        return
    if cmake:
        if (Counter(_REGISTRATION.findall(original)) - Counter(_REGISTRATION.findall(content))
                or Counter(_OVERRIDE.findall(content)) - Counter(_OVERRIDE.findall(original))
                or _test_inputs(original) - _test_inputs(content)):
            raise ValueError("Preserve test registrations, properties and sources. Do not add CTest skip or "
                             "override rules. New tests should return a nonzero exit code on failure.")
    elif _test_source(name, path, original):
        raise ValueError(f"Existing test file {name} is protected. Fix the implementation or add a new test file.")


_SUMMARY = re.compile(r"^[ \t]*(\d{1,3})% tests passed, (\d{1,10}) tests failed out of (\d{1,10})[ \t\r]*$", re.M)
_CASE = re.compile(
    r"^[ \t]*\d+/\d+[ \t]+Test[ \t]+#\d+:[ \t]+(.+?)[ \t]+\.{2,}[ \t]*"
    r"(?:\*{3})?(Passed|Failed|Skipped|Not Run(?: \(Disabled\))?|(?:Subprocess aborted\*{3})?Exception|Timeout)(?!\w)",
    re.M,
)


class SuiteInventory:
    """Keep names and outcomes before the sandbox trims the middle of a long log."""

    def __init__(self, suite: Suite) -> None:
        self.suite = suite
        self._in_summary = False
        self.entries: list[tuple[str, str]] = []
        self._pending = b""
        self._remaining = 512 * 1024

    def feed(self, chunk: bytes) -> None:
        if self._remaining < 0:
            return
        lines, _, last = (self._pending + chunk).rpartition(b"\n")
        self._pending = last[-16384:]
        if self.suite == "pytest":
            rows = self._pytest_rows(lines)
        elif b"Test " in lines:
            rows = _CASE.findall(lines.decode("utf-8", errors="replace"))
        else:
            return
        for name, status in rows:
            self._remaining -= len(name.encode("utf-8"))
            if self._remaining < 0 or len(self.entries) >= 10_000:
                self._remaining = -1
                self.entries.clear()  # Never treat a partial inventory as a complete suite.
                return
            self.entries.append((name, status))

    def _pytest_rows(self, lines: bytes):
        for line in lines.splitlines():
            if line.strip(b"= ") == b"short test summary info":
                self._in_summary = True
                self.entries.clear()
            elif self._in_summary and line.startswith((b"PASSED ", b"FAILED ")):
                yield line[7:].decode("utf-8", errors="replace"), "Passed" if line.startswith(b"P") else "Failed"


def _cases(result: CommandResult) -> list[tuple[str, str]]:
    cases = result.test_cases if result.test_cases is not None else _CASE.findall(result.stdout)
    # CTest includes skipped tests in its total, but excludes explicitly disabled ones.
    return [(name, status) for name, status in cases if status != "Not Run (Disabled)"]


def _partial_record(result: CommandResult) -> bool:
    """Only older records lack the streamed inventory when the middle of a log was trimmed."""
    return result.test_cases is None and "... output truncated ..." in result.stdout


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
    current = _cases(candidate)
    if len(current) != total and not _partial_record(candidate):
        return "CTest results were incomplete, inconsistent or exceeded the inventory limit. Check the suite."
    if any(status not in ("Passed", "Skipped") for _, status in current):
        return "Individual CTest failures conflict with the passing summary. Check the suite."
    passed = Counter(name for name, status in current if status == "Passed")
    if not passed:
        return "CTest did not execute any passing tests. Check for skipped or disabled tests."
    if baseline:
        return _ctest_regression(baseline, total, current, passed)
    return ""


def _ctest_regression(baseline: CommandResult, total: int, current: list[tuple[str, str]],
                      passed: Counter[str]) -> str:
    original = _cases(baseline)
    before = _last_summary(baseline.stdout)
    if before and len(original) != int(before[3]) and not _partial_record(baseline):
        return "The original CTest inventory was incomplete. Review the test configuration."
    required = Counter(name for name, status in original if status != "Skipped")
    if len(current) < total:
        required &= Counter(name for name, _ in current)
    lost = required - passed
    if lost:
        return "CTest lost or skipped existing tests: " + ", ".join(sorted(lost))[:500]
    if before and total < int(before[3]):
        return f"CTest test count decreased from {before[3]} to {total}."
    return ""


_PYTEST_COUNTS = re.compile(
    r"\b(\d{1,10}) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|subtests passed|reruns?)\b"
)


def _pytest_summary(line: str) -> str:
    counts, _, duration = line.strip(" =\t\r").rpartition(" in ")
    if re.fullmatch(r"\d+(?:\.\d+)?s(?: \([\d:]+\))?", duration):
        if all(_PYTEST_COUNTS.fullmatch(part) for part in counts.split(", ")):
            return counts
    return ""


def suite_summary(suite: Suite | None, output: str) -> str:
    if suite == "CTest":
        return ctest_summary(output)
    if suite == "pytest":
        for line in reversed(output.splitlines()):
            if counts := _pytest_summary(line):
                return counts
    return ""


def toolchain_issue(suite: Suite | None, result: CommandResult) -> str:
    missing_pytest = result.exit_code == 1 and "No module named pytest" in result.stderr
    if suite == "pytest" and (result.exit_code == 127 or missing_pytest):
        return "Install pytest in the sandbox image or select an image with Python and pytest using --image."
    if suite == "CTest" and result.exit_code == 127:
        return "Use --image with a C++ toolchain, CMake and CTest, or build the default with autodev demo --build."
    return ""


def failure_hint(suite: Suite | None, result: CommandResult) -> str:
    if problem := toolchain_issue(suite, result):
        return problem
    if suite == "CTest" and "No tests were found" in result.stderr + result.stdout:
        return "CTest found no tests. Register a regression test with enable_testing() and add_test()."
    if suite == "pytest" and result.exit_code == 5:
        return "pytest collected no tests. Check test discovery and add a test in tests/test_*.py."
    return ""


def redact_test_output(suite: Suite | None, output: str) -> str:
    """A local key like '1' or 'tests' must not invalidate the saved test counts."""
    masked = redact(output)
    if not suite or masked == output:
        return masked

    def safe_line(line: str) -> str:
        # Retain only fixed framework syntax and counts. Names and diagnostics are still private.
        if suite == "CTest":
            if _SUMMARY.fullmatch(line):
                return line
            if case := _CASE.match(line):
                return (line[:case.start(1)] + redact(case[1]) + line[case.end(1):case.end()]
                        + redact(line[case.end():]))
        elif _pytest_summary(line):
            return line
        return redact(line)

    return "\n".join(safe_line(line) for line in output.split("\n"))


def _pytest_regression(baseline: CommandResult, passed: Counter[str]) -> str:
    required = Counter()
    for name, outcome in baseline.test_cases or []:
        if outcome == "Failed" and name not in passed:
            # pytest can append " - reason" after a failed node ID. Paths and
            # parameter IDs may themselves contain " - ", so compare whole IDs.
            name = next((name[:m.start()] for m in re.finditer(" - ", name)
                         if name[:m.start()] in passed), name)
        required[name] += 1
    if lost := required - passed:
        return "pytest lost or skipped existing tests: " + ", ".join(sorted(lost))[:500]
    return ""


def suite_problem(suite: Suite, candidate: CommandResult, baseline: CommandResult | None = None) -> str:
    if suite == "CTest":
        return ctest_problem(candidate, baseline)
    entries = _PYTEST_COUNTS.findall(suite_summary(suite, candidate.stdout))
    counts = {status: int(n) for n, status in entries}
    if not counts or len(counts) != len(entries):
        return "pytest did not report test counts. Check that the terminal summary is enabled."
    if not counts.get("passed") or any(counts.get(key) for key in ("failed", "error", "errors")):
        return "pytest must execute at least one passing test with no failures or errors."
    # Older records and the original explicit command have only counts.
    cases = candidate.test_cases
    if cases is not None and (len(cases) != counts["passed"] or any(status != "Passed" for _, status in cases)):
        return "pytest did not report a complete list of passing tests. Check the short test summary."
    if baseline:
        before = _PYTEST_COUNTS.findall(suite_summary(suite, baseline.stdout))
        required = sum(int(n) for n, status in before if status in ("passed", "failed"))
        if counts["passed"] < required:
            return f"pytest executed fewer tests: {counts['passed']} passed, expected at least {required}."
        if baseline.test_cases is not None:
            if len(baseline.test_cases) != required or cases is None:
                return "The pytest case list was incomplete. Review the test configuration."
            return _pytest_regression(baseline, Counter(name for name, _ in cases))
    return ""
