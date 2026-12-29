"""Real builds for an unregistered C++ test suite and a Python project without pytest configuration."""

import json
import os
import shutil
import subprocess

import pytest

from autodev.cli import app
from autodev.providers.openai_compatible import OpenAICompatibleProvider

pytestmark = pytest.mark.integration
SUBMIT = {"action": "finish", "status": "success"}


def tool(name, path, **args):
    return {"action": "tool", "tool": name, "arguments": {"path": path, **args}}


@pytest.fixture
def repair(cli_home, monkeypatch, capsys):
    def run(repo, image, actions):
        if not shutil.which("docker") or subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, timeout=20
        ).returncode:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(f"CI needs the local sandbox image {image}")
            pytest.skip(f"Build {image} for this Docker integration test")
        monkeypatch.setenv("LLM_API_KEY", "local-test-placeholder")
        monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
        monkeypatch.setenv("LLM_MODEL", "fixture")
        views = []
        replies = iter(actions)

        def generate(self, messages):
            views.append(json.loads(messages[-1]["content"]))
            return json.dumps(next(replies))

        monkeypatch.setattr(OpenAICompatibleProvider, "generate", generate)
        monkeypatch.chdir(repo)
        assert app(["init", "--image", image]) == 0
        capsys.readouterr()
        status = app(["run", "Fix the calculation and cover it with a regression test", "--json"])
        out = capsys.readouterr()
        assert status == 0, out
        details = json.loads(out.out)
        assert details["verified"] and details["model_turns"] == len(actions)
        return details, views

    return run


def test_add_a_failing_regression_then_fix_a_cpp_library_without_tests(make_repo, repair):
    cmake = "cmake_minimum_required(VERSION 3.18)\nproject(delta LANGUAGES CXX)\nadd_library(delta diff.cpp)\n"
    repo = make_repo({"CMakeLists.txt": cmake, "diff.cpp": "int diff(int a, int b) { return a + b; }\n"})
    registration = ("enable_testing()\nadd_executable(check_delta tests/check.cpp)\n"
                    "target_link_libraries(check_delta PRIVATE delta)\nadd_test(NAME delta COMMAND check_delta)\n")
    result, views = repair(repo, "autodev-cpp-sandbox:latest", [
        tool("read_file", "CMakeLists.txt"),
        tool("edit_file", "tests/check.cpp",
             content="int diff(int, int);\nint main() { return diff(7, 2) == 5 ? 0 : 1; }\n"),
        tool("edit_file", "CMakeLists.txt", content=cmake + registration), SUBMIT,
        tool("read_file", "diff.cpp"), tool("replace_text", "diff.cpp", old="a + b", new="a - b"), SUBMIT,
    ])
    assert result["baseline_exit_code"] == 8 and "enable_testing()" in views[0]["feedback"]
    assert views[4]["test_result"]["exit_code"] == 8 and "1 tests failed" in views[4]["test_result"]["stdout"]
    assert result["verification_runs"] == 2 and "0 tests failed out of 1" in result["test_summary"]
    assert result["modified_files"] == ["tests/check.cpp", "CMakeLists.txt", "diff.cpp"]


def test_fix_an_aborting_cpp_test_without_disabling_assertions(make_repo, repair):
    cmake = ("cmake_minimum_required(VERSION 3.18)\nproject(receipt LANGUAGES CXX)\nenable_testing()\n"
             "add_executable(check tests/check.cpp net.cpp)\nadd_test(NAME price COMMAND check)\n")
    repo = make_repo({
        "CMakeLists.txt": cmake,
        "net.cpp": "int net(int price, int discount) { return price + discount; }\n",
        "tests/check.cpp": "#include <cassert>\nint net(int,int);\nint main() { assert(net(30,5)==25); }\n",
    })
    result, views = repair(repo, "autodev-cpp-sandbox:latest", [
        tool("read_file", "CMakeLists.txt"),
        tool("edit_file", "CMakeLists.txt", content=cmake + "target_compile_definitions(check PRIVATE NDEBUG)\n"),
        tool("read_file", "net.cpp"),
        tool("replace_text", "net.cpp", old="price + discount", new="price - discount"), SUBMIT,
    ])
    assert result["baseline_exit_code"] == 8 and "net(30,5)==25" in views[0]["feedback"]
    assert "NDEBUG" in views[2]["feedback"]
    assert result["modified_files"] == ["net.cpp"] and (repo / "CMakeLists.txt").read_text() == cmake
    assert "0 tests failed out of 1" in result["test_summary"]


def test_pytest_without_config_preserves_original_tests_and_runs_an_added_case(make_repo, repair):
    original = ("from fees import blocks\n\ndef test_partial(): assert blocks(11) == 2\n"
                "def test_exact(): assert blocks(10) == 1\n")
    repo = make_repo({"fees.py": "def blocks(n):\n    return n // 10\n", "tests/test_fees.py": original})
    result, views = repair(repo, "autodev-pytest-sandbox:latest", [
        tool("edit_file", "pytest.ini", content="[pytest]\naddopts = -k exact\n"),
        tool("read_file", "fees.py"), tool("replace_text", "fees.py", old="n //", new="(n + 9) //"),
        tool("edit_file", "tests/test_zero.py",
             content="from fees import blocks\n\ndef test_boundary(): assert (blocks(0), blocks(1)) == (0, 1)\n"),
        SUBMIT,
    ])
    assert views[0]["baseline"]["exit_code"] == 1 and result["baseline_summary"] == "1 failed, 1 passed"
    assert "pytest settings" in views[1]["feedback"] and not (repo / "pytest.ini").exists()
    assert result["suite"] == "pytest" and result["test_summary"] == "3 passed"
    assert (repo / "tests/test_fees.py").read_text() == original
    assert not (repo / ".pytest_cache").exists() and not (repo / "__pycache__").exists()


def test_pytest_rejects_same_count_when_a_supported_unit_disappears(make_repo, repair):
    source = 'SUPPORTED = ["s", "ms"]\n\ndef factor(unit):\n    return 100 if unit == "s" else 1\n'
    tests = ('import pytest\nfrom units import SUPPORTED, factor\n'
             '@pytest.mark.parametrize("unit", SUPPORTED)\n'
             'def test_factor(unit): assert factor(unit) == {"ms": 1, "tick": 1, "s": 1000}[unit]\n')
    repo = make_repo({"units.py": source, "tests/test_units.py": tests, "pytest.ini": "[pytest]\naddopts = -q\n"})
    result, views = repair(repo, "autodev-pytest-sandbox:latest", [
        tool("read_file", "units.py"),
        tool("replace_text", "units.py", old='["s", "ms"]', new='["tick", "ms"]'), SUBMIT,
        tool("read_file", "units.py"), tool("edit_file", "units.py", content=source.replace("100 ", "1000 ")),
        SUBMIT,
    ])
    assert views[3]["test_result"]["exit_code"] == 0
    assert "test_factor[s]" in views[3]["verification_issue"]
    assert result["verification_runs"] == 2 and result["test_summary"] == "2 passed"
    assert (repo / "tests/test_units.py").read_text() == tests
    assert (repo / "units.py").read_text() == source.replace("100 ", "1000 ")
