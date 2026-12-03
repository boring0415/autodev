import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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
