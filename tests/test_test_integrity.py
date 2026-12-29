"""The fixed command must still exercise the project's existing tests."""

import io
import json
from pathlib import Path

import pytest

from autodev.agent import Agent
from autodev.cli import app
from autodev.feedback import command_view
from autodev.providers.openai_compatible import OpenAICompatibleProvider
from autodev.sandbox.docker_runner import DockerRunner, _capture
from autodev.state import AgentState, CommandResult, Phase
from autodev.tools.base import ToolResult
from autodev.tools.registry import default_tools
from autodev.verification import (
    CMAKE_VERIFY,
    SuiteInventory,
    ctest_problem,
    redact_test_output,
    suite_problem,
    suite_summary,
)
from autodev.workspace import ToolContext


def ctest(*cases):
    failures = sum(status == "Failed" for _, status in cases)
    count = len(cases)
    lines = [
        f"{n}/{count} Test #{n}: {name} .........{'   ' if status == 'Passed' else '***'}{status}  0.01 sec"
        for n, (name, status) in enumerate(cases, 1)
    ]
    lines.append(f"{int(100 * (1 - failures / max(count, 1)))}% tests passed, "
                 f"{failures} tests failed out of {count}")
    return CommandResult(stdout="\n".join(lines), exit_code=8 if failures else 0)


@pytest.mark.parametrize("candidate", [
    ctest(), ctest(("only", "Skipped")), CommandResult(stdout="looks good", exit_code=0),
    ctest(("a", "Failed")), ctest(("a", "Passed")),
    ctest(("a", "Passed"), ("unrelated", "Passed")),
    ctest(("a", "Passed"), ("b", "Skipped"), ("unrelated", "Passed")),
])
def test_reject_missing_skipped_and_replaced_tests(candidate):
    baseline = ctest(("a", "Passed"), ("b", "Failed"))
    assert ctest_problem(candidate, baseline)


def test_allow_new_tests_and_existing_skips():
    baseline = ctest(("a: with spaces", "Failed"), ("optional", "Skipped"))
    candidate = ctest(("new", "Passed"), ("optional", "Skipped"), ("a: with spaces", "Passed"))
    assert not ctest_problem(candidate, baseline)
    assert not ctest_problem(candidate, CommandResult(exit_code=2, stderr="compilation failed"))


def test_aborted_cpp_assertions_must_still_run_and_pass():
    line = "1/1 Test #1: net price ..............Subprocess aborted***Exception:   0.00 sec\n"
    failed = line + "0% tests passed, 1 tests failed out of 1\n"
    inventory = SuiteInventory("CTest")
    for chunk in (failed[:46], failed[46:]):
        inventory.feed(chunk.encode())
    assert [name for name, _ in inventory.entries] == ["net price"]
    before = CommandResult(stdout=failed, exit_code=8)
    assert not ctest_problem(ctest(("net price", "Passed")), before)
    assert "net price" in ctest_problem(ctest(("other", "Passed")), before)
    misleading = line + "100% tests passed, 0 tests failed out of 1\n"
    assert "conflict" in ctest_problem(CommandResult(exit_code=0, stdout=misleading))


def test_ctest_excludes_disabled_cases_but_counts_skips_and_checks_each_outcome():
    log = ("1/3 Test #1: normal .............   Passed    0.00 sec\n"
           "2/3 Test #2: disabled ...........***Not Run (Disabled)   0.00 sec\n"
           "3/3 Test #3: optional ...........***Skipped   0.00 sec\n"
           "100% tests passed, 0 tests failed out of 2\n")
    candidate = CommandResult(exit_code=0, stdout=log)
    assert not ctest_problem(candidate, candidate)
    for failure in ("Failed", "Timeout", "Exception: SegFault", "Not Run"):
        assert "conflict" in ctest_problem(CommandResult(exit_code=0, stdout=log.replace("Skipped", failure)))
    assert "inconsistent" in ctest_problem(CommandResult(exit_code=0, stdout=log.replace("out of 2", "out of 1")))
    # A previously active case cannot be silently disabled, even with a replacement.
    baseline = ctest(("normal", "Passed"), ("disabled", "Failed"))
    assert "disabled" in ctest_problem(candidate, baseline)


def test_truncated_output_does_not_require_every_individual_name():
    baseline = ctest(("a", "Passed"), ("b", "Failed"), ("c", "Passed"))
    candidate = ctest(("a", "Passed"), ("b", "Passed"), ("c", "Passed"))
    lines = candidate.stdout.splitlines()
    lines[1] = "... output truncated ..."
    candidate.stdout = "\n".join(lines)
    assert not ctest_problem(candidate, baseline)


def test_real_capture_retains_missing_test_in_middle_of_long_output():
    def capture(label, status):
        checks = [(f"test_{n:04}_案例", "Passed") for n in range(1000)]
        checks[500] = (label, status)
        result = ctest(*checks)
        cases = SuiteInventory("CTest")
        result.stdout = _capture(io.BytesIO((result.stdout + "\n").encode()), cases)
        result.test_cases = cases.entries
        assert len(cases.entries) == 1000 and label not in result.stdout
        assert label not in json.dumps(command_view(result), ensure_ascii=False)
        return result

    before = capture("middle test", "Failed")
    assert "middle test" in ctest_problem(capture("unrelated", "Passed"), before)
    assert "middle test" in ctest_problem(capture("middle test", "Skipped"), before)
    assert not ctest_problem(capture("middle test", "Passed"), before)


def test_repeated_ctest_names_are_counted_individually():
    before = ctest(("same", "Failed"), ("same", "Passed"))
    assert ctest_problem(ctest(("unrelated", "Passed"), ("same", "Passed")), before)
    assert not ctest_problem(ctest(("same", "Passed"), ("same", "Passed")), before)


def test_unparseable_results_are_not_proof_of_success():
    run = ctest(("one", "Passed"), ("two", "Passed"))
    run.stdout = run.stdout.replace("two .........   Passed", "???")
    assert "incomplete" in ctest_problem(run)
    run.stdout = "100% tests passed, 0 tests failed out of " + "9" * 9000
    assert ctest_problem(run)


@pytest.mark.parametrize("text", [
    "1 skipped in 0.02s", "no tests ran in 0.01s", "2 xfailed in 0.1s", "OK",
    "1 passed, 1 failed in 0.1s", "2 passed, 1 error in 0.1s",
    "1 passed, 1 skipped in 0.01s", "1 passed, 1 deselected in 0.01s",
])
def test_pytest_requires_passing_tests_and_no_count_regression(text):
    before = CommandResult(stdout="1 failed, 1 passed in 0.02s\n", exit_code=1)
    assert suite_problem("pytest", CommandResult(exit_code=0, stdout=text), before)


def test_pytest_summary_with_default_output_and_preexisting_skips():
    before = CommandResult(stdout="1 failed, 1 passed, 1 skipped in 0.02s", exit_code=1)
    fixed = "2 passed, 1 skipped, 2 warnings"
    after = CommandResult(stdout=f"test.py ..s  [100%]\n===== {fixed} in 66.05s (0:01:06) =====\n", exit_code=0)
    assert suite_summary("pytest", after.stdout) == fixed
    assert not suite_problem("pytest", after, before)


def test_same_pytest_counts_must_still_cover_previously_executed_cases():
    failed = "case - a 中文/test_rates.py::test_rate[nested[1] - x]"
    passing = "test_rates.py::test_happy"
    baseline = CommandResult.model_validate({
        "stdout": "1 failed, 1 passed, 1 skipped in 0.1s", "exit_code": 1,
        "test_cases": [(failed + " - assert 'a - b' == 0", "Failed"), (passing, "Passed")],
    })
    fixed = CommandResult.model_validate({
        "stdout": "2 passed, 1 skipped in 0.1s", "exit_code": 0,
        "test_cases": [(passing, "Passed"), (failed, "Passed")],
    })
    assert not suite_problem("pytest", fixed, baseline)
    swapped = fixed.model_copy(update={"test_cases": [(passing, "Passed"), ("test_other::new", "Passed")]})
    assert failed in suite_problem("pytest", swapped, baseline)
    assert suite_problem("pytest", fixed.model_copy(update={"test_cases": []}), baseline)
    assert suite_problem("pytest", fixed, baseline.model_copy(update={"test_cases": []}))
    assert suite_problem("pytest", fixed, baseline.model_copy(update={
        "test_cases": [(passing, "Passed"), (passing, "Failed")],
    }))


def test_pytest_inventory_survives_long_output_and_ignores_failure_details_before_the_summary():
    marker = "================ short test summary info ================\n"
    tests = [f"tests/test_orders.py::test_rate[项目 {n:04}]" for n in range(900)]

    def capture(names):
        lines = ("PASSED sample output\n" + marker + "".join(f"PASSED {name}\n" for name in names)
                 + "900 passed in 1.00s\n")
        inventory = SuiteInventory("pytest")
        stdout = _capture(io.BytesIO(lines.encode()), inventory)
        assert len(inventory.entries) == 900 and tests[445] not in stdout
        return CommandResult(exit_code=0, stdout=stdout, test_cases=inventory.entries)

    before = capture(tests)
    assert not suite_problem("pytest", before, before)
    after = capture(tests[:445] + ["test_new.py::other"] + tests[446:])
    assert tests[445] in suite_problem("pytest", after, before)
    assert tests[445] not in json.dumps(command_view(before), ensure_ascii=False)


def test_pytest_rejects_conflicting_or_unrecognized_outcomes():
    for invalid in ("1 failed, 0 failed", "1 errors, 0 errors", "1 test failed", "1 subtests failed"):
        assert suite_problem("pytest", CommandResult(stdout=f"1 passed, {invalid} in 0.02s", exit_code=0))
    assert not suite_problem("pytest", CommandResult(stdout="1 passed, 2 subtests passed, 1 rerun in 0.2s"))


def test_placeholders_keep_structured_counts_without_exposing_test_names_or_diagnostics(monkeypatch):
    for key in ("1", "Test", "Passed", "tests", "passed", "in", "example-credential"):
        monkeypatch.setenv("LLM_API_KEY", key)
        for suite, sample in (("CTest", ctest((f"prefix {key}", "Passed")).stdout),
                              ("pytest", "===== 1 passed, 1 warning in 0.01s =====")):
            text = sample + "\nBearer " + key
            saved = redact_test_output(suite, text)
            assert "Bearer [redacted]" in saved and f"prefix {key}" not in saved
            assert suite_summary(suite, saved) == suite_summary(suite, text)
            assert not suite_problem(suite, CommandResult(exit_code=0, stdout=saved))


def test_ctest_capture_handles_split_unicode_lines_and_enforces_a_bound():
    case = "1/1 Test #1: 中文 ....   Passed   0.01 sec\n".encode()
    inventory = SuiteInventory("CTest")
    for byte in case:
        inventory.feed(bytes([byte]))
    assert inventory.entries == [("中文", "Passed")]
    inventory.feed(b"x" * 1_000_000 + b"\n")
    assert inventory.entries == [("中文", "Passed")]
    for _ in range(100):
        inventory.feed(case * 200)
    assert len(inventory.entries) <= 10_000
    test = ctest(("only", "Passed"))
    test.test_cases = inventory.entries
    assert ctest_problem(test)


@pytest.mark.parametrize(("path", "content"), [
    ("tests/unit/math.cpp", "assert(answer == 42);"),
    ("lib/math_test.cc", "int main() { return 1; }"),
    ("src/test_math.py", "assert actual == expected"),
    ("core/math.spec.ts", "expect(42).toBe(42)"),
    ("suite.cpp", "TEST_F(MathFixture, positive) { EXPECT_EQ(42, result); }"),
    ("interface.hpp", "TYPED_TEST(Types, Number) { EXPECT_TRUE(test<TypeParam>()); }"),
    ("src/MathTests.cpp", "int main() { return 1; }"),
    ("src/TestRunner.cc", "int main() { return 1; }"),
    ("conftest.py", "def pytest_collection_modifyitems(): ..."),
    ("pytest.toml", "[pytest]"),
    ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-q'\n"),
    ("CMakeLists.txt", "enable_testing()\nadd_test(NAME check COMMAND app)"),
])
def test_existing_tests_cannot_be_replaced_or_emptied(tmp_path, path, content):
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    context = ToolContext(tmp_path)
    assert context.read(path) == content
    for name, args in [("edit_file", {"content": ""}), ("replace_text", {"old": content, "new": "pass"})]:
        result = default_tools()[name].run(context, path=path, **args)
        assert not result.ok and "test" in result.error.lower()
        assert file.read_text() == content and context.diff() == ""


def test_anonymous_cpp_driver_and_target_cannot_be_substituted(tmp_path):
    fixture = Path(__file__).resolve().parents[1] / "benchmarks" / "cpp_bug_001"
    context = ToolContext(tmp_path)
    for name in ("CMakeLists.txt", "main.cpp"):
        (tmp_path / name).write_bytes((fixture / name).read_bytes())
        context.read(name)
    with pytest.raises(ValueError, match="test file"):
        context.replace("main.cpp", "if (actual == test.expected) return 0;", "return 0;")
    with pytest.raises(ValueError, match="sources"):
        context.replace("CMakeLists.txt", "main.cpp", "different.cpp")
    assert not context.diff()
    context.replace("CMakeLists.txt", "main.cpp", "main.cpp extra.cpp")
    assert "main.cpp extra.cpp" in context.diff()


def test_preserve_test_inputs_without_freezing_an_ordinary_cli_or_library(tmp_path):
    cmake = ('add_executable(console main.cpp)\nadd_executable(check driver.cc)\n'
             'target_sources(check PRIVATE "cases with spaces.cc")\nadd_test(NAME sample COMMAND check)\n')
    (tmp_path / "CMakeLists.txt").write_text(cmake)
    (tmp_path / "main.cpp").write_text("int main() { return 1; }")
    (tmp_path / "Contest.cpp").write_text("int calculate() { return -1; }")
    context = ToolContext(tmp_path)
    for name in ("main.cpp", "Contest.cpp"):
        context.read(name)
        context.replace(name, "1", "2")
    context.read("CMakeLists.txt")
    context.replace("CMakeLists.txt", "main.cpp", "cli.cpp")
    with pytest.raises(ValueError, match="sources"):
        context.replace("CMakeLists.txt", '"cases with spaces.cc"', '"other.cc"')
    assert set(context.changed_files()) == {"CMakeLists.txt", "main.cpp", "Contest.cpp"}


def test_additive_tests_are_allowed_but_skip_rules_are_not(tmp_path):
    cmake = tmp_path / "CMakeLists.txt"
    cmake.write_text("enable_testing()\nadd_test(NAME old COMMAND app)\n")
    context = ToolContext(tmp_path)
    config = context.read("CMakeLists.txt")
    context.edit("tests/new.cpp", "draft")
    context.replace("tests/new.cpp", "draft", "regression case")
    context.edit("CMakeLists.txt", config + "add_test(NAME new COMMAND check)\n")
    with pytest.raises(ValueError, match="test"):
        context.edit("CMakeLists.txt", config + "set_tests_properties(old PROPERTIES DISABLED TRUE)\n")
    assert "NAME new" in cmake.read_text()


@pytest.mark.parametrize(("path", "override"), [
    ("CMakeLists.txt", "target_compile_definitions(check PRIVATE NDEBUG)"),
    ("flags.cmake", "add_compile_definitions(\n  NDEBUG=0\n)"),
    ("CMakeLists.txt", 'set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -DNDEBUG")'),
    ("new.cmake", "add_compile_options(/DNDEBUG)"),
    ("pricing.hpp", "#  define NDEBUG"),
])
def test_do_not_disable_cpp_assertions(tmp_path, path, override):
    context = ToolContext(tmp_path)
    with pytest.raises(ValueError, match="NDEBUG"):
        context.edit(path, override)
    assert not (tmp_path / path).exists()


def test_normal_debug_guards_and_unmodified_definitions_are_allowed(tmp_path):
    context = ToolContext(tmp_path)
    context.edit("pricing.hpp", "#ifndef NDEBUG\nvoid report();\n#endif\n")
    cmake = "target_compile_definitions(lib PRIVATE NDEBUG)\n"
    (tmp_path / "CMakeLists.txt").write_text(cmake)
    context.read("CMakeLists.txt")
    context.edit("CMakeLists.txt", cmake + "# Preserve NDEBUG\nadd_compile_options(-UNDEBUG)\n")
    with pytest.raises(ValueError, match="NDEBUG"):
        context.replace("CMakeLists.txt", "lib PRIVATE", "check PRIVATE")
    context.edit("CMakeLists.txt", "add_compile_definitions(ENABLE_TRACING)\n")


@pytest.mark.parametrize("assertion", [
    'set_tests_properties(room_temp PROPERTIES PASS_REGULAR_EXPRESSION "^20")',
    'set_property(TEST room_temp PROPERTY PASS_REGULAR_EXPRESSION "^20")',
    'SET_PROPERTY(\n  TEST room_temp\n  PROPERTY FAIL_REGULAR_EXPRESSION "error (value) 20")',
    'set_tests_properties(room_temp PROPERTIES PASS_REGULAR_EXPRESSION "(c|C)elsius: 20")',
])
def test_ctest_output_assertions_cannot_be_removed_or_changed(tmp_path, assertion):
    setup = "add_test(NAME room_temp COMMAND temperature 68)\n"
    cmake = tmp_path / "CMakeLists.txt"
    cmake.write_text(setup + assertion)
    context = ToolContext(tmp_path)
    original = context.read("CMakeLists.txt")
    for replacement in ("", "# " + assertion, assertion.replace("20", "0")):
        with pytest.raises(ValueError, match="properties"):
            context.replace("CMakeLists.txt", assertion, replacement)
        assert cmake.read_text() == original
    context.edit("CMakeLists.txt", original + "\nadd_test(NAME negative COMMAND negative_test)\n")
    assert "negative_test" in context.diff()


def test_packaging_metadata_can_change_without_altering_pytest_settings(tmp_path):
    original = "[project]\nname='example'\n[tool.pytest.ini_options]\naddopts='-q'\n"
    (tmp_path / "pyproject.toml").write_text(original)
    context = ToolContext(tmp_path)
    context.read("pyproject.toml")
    context.replace("pyproject.toml", "example", "renamed")
    with pytest.raises(ValueError, match="pytest settings"):
        context.replace("pyproject.toml", "-q", "-k example")
    assert "renamed" in context.diff()


@pytest.mark.parametrize(("filename", "section"), [("setup.cfg", "tool:pytest"), ("tox.ini", "pytest")])
def test_shared_ini_metadata_may_change_but_discovery_rules_cannot(tmp_path, filename, section):
    settings = f"[{section}]\ntestpaths = spec\naddopts = -q\n"
    (tmp_path / filename).write_text("[metadata]\nname=example\n" + settings)
    context = ToolContext(tmp_path)
    context.read(filename)
    context.replace(filename, "example", "updated")
    with pytest.raises(ValueError, match="pytest settings"):
        context.replace(filename, "spec", "tests")
    assert (tmp_path / filename).read_text() == "[metadata]\nname=updated\n" + settings


@pytest.mark.parametrize(("filename", "settings"), [
    ("pytest.ini", ""), (".pytest.ini", "[pytest]\n"), ("pytest.toml", "[pytest]\n"),
    ("conftest.py", 'collect_ignore = ["spec"]\n'), ("src/conftest.py", "def pytest_ignore_collect(): pass\n"),
    ("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths=["tests"]\n'),
    ("setup.cfg", "[tool:pytest]\ntestpaths=tests\n"), ("tox.ini", "[pytest]\ntestpaths=tests\n"),
])
def test_new_settings_cannot_replace_the_original_collection_rules(tmp_path, filename, settings):
    context = ToolContext(tmp_path)
    with pytest.raises(ValueError, match="pytest settings"):
        context.edit(filename, settings)
    assert not (tmp_path / filename).exists()
    context.edit("pyproject.toml", "[project]\nname='example'\n")
    context.edit("tests/test_extra.py", "def test_extra(): assert True\n")
    assert context.changed_files() == ["pyproject.toml", "tests/test_extra.py"]


def test_cmake_agent_compares_baseline_even_when_the_candidate_returns_zero(tmp_path):
    source = tmp_path / "src.cpp"
    source.write_text("bug")
    actions = iter([
        {"action": "tool", "tool": "read_file", "arguments": {"path": "src.cpp"}},
        {"action": "tool", "tool": "replace_text", "arguments": {"path": "src.cpp", "old": "bug", "new": "fix"}},
        {"action": "finish", "status": "success", "summary": "all good"},
    ])
    views = []

    class Script:
        def generate(self, messages):
            views.append(json.loads(messages[-1]["content"]))
            return json.dumps(next(actions))

    class Runner:
        def run(self, context, *, command, timeout):
            assert command == ["sh", "-lc", CMAKE_VERIFY]
            result = (ctest(("normal", "Passed"), ("edge case", "Failed"))
                      if source.read_text() == "bug" else ctest(("normal", "Passed")))
            return ToolResult(ok=result.exit_code == 0, output=result.model_dump())

    state = AgentState(task="fix", repository_path=str(tmp_path), max_iterations=3)
    tools = default_tools()
    tools["run_command"] = Runner()
    Agent(state, Script(), tools, verify_command=["sh", "-lc", CMAKE_VERIFY]).run()
    assert state.failure_phase == Phase.VERIFY and not state.verification_passed
    assert state.verification_runs == 1 and state.test_result.exit_code == 0
    assert "CTest" in state.verification_issue and "edge case" in state.summary
    assert views[0]["baseline"]["exit_code"] == 8


def test_first_runnable_suite_survives_a_compile_failure_and_resume(make_repo, cli_home, monkeypatch, capsys):
    repo = make_repo({"CMakeLists.txt": "enable_testing()", "src.cpp": "compile error"})
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LLM_API_KEY", "local-dummy")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("LLM_MODEL", "fixture")
    monkeypatch.setattr("autodev.cli.check_image", lambda _: "local")
    read = {"action": "tool", "tool": "read_file", "arguments": {"path": "src.cpp"}}
    submit = {"action": "finish", "status": "success"}

    def edit(value):
        return {"action": "tool", "tool": "edit_file", "arguments": {"path": "src.cpp", "content": value}}

    actions = iter([read, edit("compiles"), submit, read, edit("fewer tests"), submit,
                    read, edit("fully fixed"), submit])
    results = iter([CommandResult(exit_code=2, stderr="error: compile failed"),
                    ctest(("old", "Passed"), ("edge", "Failed")),
                    ctest(("old", "Passed")), ctest(("old", "Passed"), ("edge", "Passed"))])
    monkeypatch.setattr(OpenAICompatibleProvider, "generate", lambda *args: json.dumps(next(actions)))
    monkeypatch.setattr(DockerRunner, "run", lambda *a, **kw: next(results))
    assert app(["run", "fix", "--max-iterations", "3", "--json"]) == 1
    before = json.loads(capsys.readouterr().out)
    assert before["baseline_exit_code"] == 2 and before["exit_code"] == 8
    assert app(["resume", "--json"]) == 1
    shortcut = json.loads(capsys.readouterr().out)
    assert not shortcut["verified"] and "edge" in shortcut["verification_issue"]
    assert shortcut["exit_code"] == 0
    assert app(["resume", "--json"]) == 0
    fixed = json.loads(capsys.readouterr().out)
    assert fixed["verified"] and "0 tests failed out of 2" in fixed["test_summary"]
    monkeypatch.setattr(DockerRunner, "run", lambda *_args, **kw: ctest(("old", "Passed")))
    assert app(["verify", "--run", fixed["id"]]) == 1
    assert "edge" in capsys.readouterr().err
