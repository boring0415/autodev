"""Run cpp_bug_001 with deterministic model replies and real Docker verification."""
import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from autodev.agent import Agent
from autodev.cli import CMAKE_VERIFY
from autodev.sandbox.docker_runner import DockerRunner
from autodev.state import AgentState, CommandResult, Phase
from autodev.tools.registry import default_tools


BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks" / "cpp_bug_001"
SOURCE_FILES = ("average.cpp", "main.cpp", "CMakeLists.txt")
VERIFY = ["sh", "-ec", CMAKE_VERIFY]
TASK = "Fix calculate_average for fractional and negative inputs. Preserve the tests."
# Authored candidate replies for this fixture. These are the model stub's data;
# all reads, edits, builds and verification decisions go through production code.
CANDIDATE = """#include <numeric>
#include <vector>

double calculate_average(const std::vector<int>& values) {{
    if (values.empty()) return 0.0;
    return {expression};
}}
"""
WRONG = "static_cast<double>(std::accumulate(values.begin(), values.end(), 0) / values.size())"
FIXED = "std::accumulate(values.begin(), values.end(), 0.0) / values.size()"


def save_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def report(directory: Path, message: str) -> None:
    print(message, flush=True)
    with (directory / "report.txt").open("a", encoding="utf-8") as stream:
        print(message, file=stream)


def check_build(directory: Path, label: str) -> dict:
    result = DockerRunner().run(VERIFY, repository_root=directory / "repo", timeout=120)
    save_json(directory / f"{label}.json", result.model_dump())
    report(directory, f"{label}: CTest/build exit {result.exit_code}\n{result.stdout}\n{result.stderr}")
    return result.model_dump()


def require_baseline(result: dict) -> None:
    if (result["exit_code"] != 8 or result["timed_out"]
            or "fractional: expected 1.5, got 1" not in result["stdout"]):
        raise RuntimeError("Expected the compiled benchmark to fail its fractional CTest case")


def prepare(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=False)
    repo = directory / "repo"
    repo.mkdir()
    for filename in SOURCE_FILES:
        shutil.copyfile(BENCHMARK / filename, repo / filename)
    for args in (["init", "-q"], ["add", "--", *SOURCE_FILES],
                 ["-c", "user.name=AutoDev Demo", "-c", "user.email=demo@localhost",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Unmodified benchmark"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    report(directory, "cpp_bug_001 · scripted provider · Docker, CMake and CTest")
    require_baseline(check_build(directory, "baseline"))


class ScriptedProvider:
    """Replay one wrong and one correct candidate, contingent on tool feedback."""

    def __init__(self):
        self.turn = 0
        self.path = ""

    def generate(self, messages):
        self.turn += 1
        state = json.loads(messages[-1]["content"])

        def tool(name, **arguments):
            return {"action": "tool", "tool": name, "arguments": arguments}

        if self.turn == 1:
            action = tool("search_code", query="std::accumulate")
        elif self.turn == 2:
            matches = state["tool_history"][-1]["result"]["output"]
            if not matches or matches[0]["path"] != "average.cpp":
                raise RuntimeError("The production search did not find the benchmark implementation")
            self.path = matches[0]["path"]
            action = tool("read_file", path=self.path)
        elif self.turn == 3:
            observation = state["tool_history"][-1]["result"]
            source = observation["output"]
            if not observation["ok"]:
                raise RuntimeError(f"Could not read the benchmark implementation: {observation['error']}")
            if not isinstance(source, str) or "std::accumulate" not in source or "values.size()" not in source:
                raise RuntimeError("The read did not return the expected benchmark implementation")
            action = {"action": "plan", "items": ["Try converting the result to double"]}
        elif self.turn in (4, 7):
            expression = WRONG if self.turn == 4 else FIXED
            action = tool("edit_file", path=self.path, content=CANDIDATE.format(expression=expression))
        elif self.turn in (5, 8):
            action = {"action": "finish", "status": "success", "summary": "Check this candidate"}
        elif self.turn == 6:
            if state["current_phase"] != "REFLECT":
                raise RuntimeError("The system did not return failed verification for a retry")
            require_baseline(state["test_result"])
            action = {"action": "plan", "items": ["CTest still reports 1. Accumulate in double before division"]}
        else:
            raise RuntimeError("Script exhausted before verified completion")
        return json.dumps(action)


def repair(directory: Path) -> None:
    repo = directory / "repo"
    baseline = json.loads((directory / "baseline.json").read_text(encoding="utf-8"))
    require_baseline(baseline)
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)
    if status or any((repo / f).read_bytes() != (BENCHMARK / f).read_bytes() for f in SOURCE_FILES):
        raise RuntimeError("Resume requires the unchanged benchmark created by --prepare-only")

    state = AgentState(task=TASK, repository_path=str(repo), max_iterations=8,
                       baseline_result=CommandResult(**baseline))
    result = Agent(state, ScriptedProvider(), default_tools(), directory / "run.jsonl", VERIFY).run()
    save_json(directory / "agent-state.json", result.model_dump())
    diff = subprocess.check_output(["git", "diff", "--no-ext-diff"], cwd=repo)
    (directory / "final.diff").write_bytes(diff)
    history = [call["result"]["output"] for call in result.tool_history if call["tool"] == "run_command"]
    for number, command in enumerate(history, 1):
        report(directory, f"Verification {number}, exit {command['exit_code']}\n{command['stdout']}\n{command['stderr']}")
    if (result.current_phase != Phase.FINISH or not result.verification_passed
            or [r["exit_code"] for r in history] != [8, 0] or result.modified_files != ["average.cpp"]):
        raise RuntimeError(f"Repair failed: {result.final_status}. Inspect {directory / 'agent-state.json'}")

    independent = check_build(directory, "independent-verification")
    if independent["exit_code"] != 0 or independent["timed_out"]:
        raise RuntimeError("Independent final verification failed")
    summary = (f"cpp_bug_001 verified with scripted replies in {result.iteration} model turns.\n"
               f"CTest exits: baseline {baseline['exit_code']}, candidates "
               f"{[r['exit_code'] for r in history]}, independent {independent['exit_code']}.\n"
               f"Files changed: {', '.join(result.modified_files)}\n"
               f"Diff: {directory / 'final.diff'}\nRun log: {directory / 'run.jsonl'}")
    (directory / "summary.txt").write_text(summary + "\n", encoding="utf-8")
    report(directory, summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path,
                        default=Path(".autodev/local-demo") / datetime.now().strftime("run-%Y%m%d-%H%M%S-%f"))
    stages = parser.add_mutually_exclusive_group()
    stages.add_argument("--prepare-only", action="store_true")
    stages.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    destination = args.directory.resolve()
    try:
        if not args.resume:
            prepare(destination)
        if not args.prepare_only:
            repair(destination)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Demo failed: {exc}\nEvidence: {destination}")
