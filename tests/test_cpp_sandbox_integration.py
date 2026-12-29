import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from autodev.cli import app
from autodev.providers.openai_compatible import OpenAICompatibleProvider
from autodev.sandbox.docker_runner import DockerRunner
from autodev.tools.base import ToolContext
from autodev.tools.registry import default_tools

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def require_docker():
    if shutil.which("docker") and not subprocess.run(
        ["docker", "info"], capture_output=True, timeout=20
    ).returncode:
        return
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail("CI requires a working Docker engine")
    pytest.skip("Docker engine unavailable")


def test_sandbox_constraints_and_compiler(tmp_path):
    commands = """
        set -eu
        g++ --version
        cmake --version
        ctest --version
        grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
        grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
        test "$(ls /sys/class/net)" = lo
        if test -f /sys/fs/cgroup/cgroup.controllers; then
            test "$(cat /sys/fs/cgroup/memory.max)" = 536870912
            test "$(cat /sys/fs/cgroup/pids.max)" = 128
            read quota period < /sys/fs/cgroup/cpu.max
            test "$quota" = "$period"
        fi
        test ! -e .git
        test ! -e .env
        test ! -e local-notes
        test "$(cat source.txt)" = original
        test "$(cat new.txt)" = agent
        touch build-output
        test -f build-output
        echo changed > source.txt
    """
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env").write_text("DEMO=private", encoding="utf-8")
    (tmp_path / "source.txt").write_text("original", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("local-notes\n", encoding="utf-8")
    (tmp_path / "local-notes").write_text("user's ignored contents", encoding="utf-8")
    subprocess.run(["git", "add", "source.txt", ".gitignore"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "Baseline"], cwd=tmp_path, check=True)
    ctx = ToolContext(tmp_path)
    ctx.read(".gitignore")
    ctx.edit(".gitignore", "")
    ctx.edit("new.txt", "agent")
    result = default_tools()["run_command"].run(ctx, command=["sh", "-c", commands], timeout=30)
    assert result.ok, result
    assert not (tmp_path / "build-output").exists()
    assert (tmp_path / "source.txt").read_text(encoding="utf-8") == "original"


def test_timed_out_container_is_removed(tmp_path):
    # Docker's default hostname identifies the actual container that ran this command.
    result = DockerRunner().run(["sh", "-c", "hostname; exec sleep 60"], repository_root=tmp_path, timeout=4)
    assert result.timed_out and result.exit_code is None, result
    container_id = result.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{12}", container_id), result
    remaining = subprocess.check_output(
        ["docker", "ps", "--all", "--quiet", "--filter", f"id={container_id}"], text=True, timeout=10
    )
    assert not remaining.strip()


def test_cpp_agent_repairs_after_observed_failure(tmp_path):
    directory = tmp_path / "demo"
    command = [sys.executable, str(ROOT / "scripts" / "demo_cpp_bug.py"), "--directory", str(directory)]
    for stage in ("--prepare-only", "--resume"):
        run = subprocess.run([*command, stage], capture_output=True, text=True, timeout=300)
        assert run.returncode == 0, run.stdout + run.stderr

    def evidence(filename):
        return json.loads((directory / filename).read_text(encoding="utf-8"))

    baseline = evidence("baseline.json")
    assert baseline["exit_code"] == 8 and "fractional: expected 1.5, got 1" in baseline["stdout"]
    state = evidence("agent-state.json")
    assert state["verification_passed"] and state["verification_runs"] == 2
    assert state["modified_files"] == ["average.cpp"]
    assert state["iteration"] == state["max_iterations"]
    history = state["tool_history"]
    for name in ("search_code", "read_file", "edit_file"):
        assert any(call["tool"] == name and call["result"]["ok"] for call in history)
    assert [c["result"]["output"]["exit_code"] for c in history if c["tool"] == "run_command"] == [8, 0]
    final = evidence("independent-verification.json")
    assert final["exit_code"] == 0 and "0 tests failed out of 4" in final["stdout"]
    assert "std::accumulate" in (directory / "final.diff").read_text(encoding="utf-8")
    assert (directory / "run.jsonl").stat().st_size > 0


def test_nested_duration_project_compiler_then_ctest_repair(make_repo, cli_home, monkeypatch, capsys, tmp_path):
    """Only model replies are scripted. Both builds, the baseline and the checkout are real."""
    fixture = ROOT / "benchmarks/cpp_duration_002"
    source = "计时 core"
    files = {f"{source}/{path.relative_to(fixture).as_posix()}": path.read_bytes()
             for pattern in ("CMakeLists.txt", "src/*", "include/*", "tests/*")
             for path in fixture.glob(pattern) if path.is_file()}
    repo = make_repo(files, name="用户 project")
    (repo / "notes.txt").write_text("untracked")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LLM_API_KEY", "local-dummy-key")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("LLM_MODEL", "scripted")
    header = source + "/include/duration.hpp"
    units = source + "/src/units.cpp"

    def tool(name, path, **args):
        return {"action": "tool", "tool": name, "arguments": {"path": path, **args}}

    submit = {"action": "finish", "status": "success"}
    actions = iter([
        tool("read_file", source + "/src/duration.cpp"), tool("read_file", header),
        {"action": "plan", "items": ["Align the header with the millisecond implementation"]},
        tool("replace_text", header, old="chrono::seconds", new="chrono::milliseconds"), submit,
        tool("search_code", source + "/src", query="milliseconds_per_unit"),
        tool("read_file", units),
        tool("replace_text", units, old="ms_per_second = 100;", new="ms_per_second = 1000;"), submit,
    ])
    views = []

    def generate(self, messages):
        views.append(json.loads(messages[-1]["content"]))
        return json.dumps(next(actions))

    monkeypatch.setattr(OpenAICompatibleProvider, "generate", generate)
    rc = app(["run", "修复编译错误和时长换算", "--worktree", "--max-iterations", "9", "--json"])
    output = capsys.readouterr()
    assert rc == 0, output
    run = json.loads(output.out)
    assert run["verified"] and run["verification_runs"] == 2
    assert run["modified_files"] == [header, units]
    assert views[0]["baseline"]["exit_code"] != 0 and "error:" in views[0]["feedback"]
    assert "parse_duration" in views[0]["feedback"]
    assert views[5]["current_phase"] == "REFLECT" and views[5]["test_result"]["exit_code"] == 8
    assert "15s: expected 15000, got 1500" in views[5]["test_result"]["stdout"]
    assert views[6]["tool_history"][-1]["result"]["output"]
    assert "0 tests failed out of 8" in (Path(run["directory"]) / "verification.txt").read_text()
    assert all((repo / name).read_bytes() == data for name, data in files.items())
    assert (repo / "notes.txt").read_text() == "untracked"
    assert not (Path(run["repository"]) / "notes.txt").exists()
    patch = tmp_path / "duration.patch"
    assert app(["show", "--patch", str(patch)]) == 0
    subprocess.run(["git", "apply", "--check", str(patch)], cwd=repo, check=True)
