"""Replay a failed repair, a correction and a fresh Docker verification without model credentials."""

import json
import os
import shlex
import shutil
import subprocess
from importlib.metadata import files
from pathlib import Path
from uuid import uuid4

from .agent import Agent
from .config import DEFAULT_IMAGE
from .diagnostics import check_image
from .logging import terminal_text
from .privacy import child_env
from .records import RunRecord
from .repository import clean_repository, git, output
from .sandbox.docker_runner import DockerRunner
from .state import AgentState, CommandResult, Phase
from .storage import home, private_directory
from .tools.registry import default_tools
from .verification import CMAKE_VERIFY, ctest_problem, ctest_summary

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


def assets() -> Path:
    """Resolve the editable checkout or the wheel's installed data, never the current project."""
    checkout = Path(__file__).resolve().parents[1]
    if (checkout / "pyproject.toml").is_file() and (checkout / "Dockerfile.sandbox.cpp").is_file():
        return checkout
    for entry in files("autodev") or ():
        if entry.parts[-3:] == ("share", "autodev", "Dockerfile.sandbox.cpp"):
            return Path(str(entry.locate())).resolve().parent
    raise ValueError("Missing AutoDev demo assets. Reinstall AutoDev from the complete distribution.")


def save_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def report(directory: Path, title: str, details: str = "", *, verbose: bool = True,
           display: bool = True) -> None:
    message = (title + "\n" + details).rstrip()
    if display:
        print(terminal_text(message if verbose else title), flush=True)
    with (directory / "report.txt").open("a", encoding="utf-8") as stream:
        print(message, file=stream)


def check_build(directory: Path, label: str, image: str, verbose: bool) -> dict:
    result = DockerRunner(image).run(VERIFY, repository_root=directory / "repo", timeout=120)
    evidence = {**result.model_dump(), "image_id": image}
    save_json(directory / f"{label}.json", evidence)
    counts = ctest_summary(result.stdout) or result.stderr[-500:]
    report(directory, f"{label}: exit {result.exit_code} · {counts}",
           result.stdout + "\n" + result.stderr, verbose=verbose)
    return evidence


def require_baseline(result: dict) -> None:
    if (result.get("exit_code") != 8 or result.get("timed_out")
            or "fractional: expected 1.5, got 1" not in result.get("stdout", "")):
        raise RuntimeError("Expected the compiled benchmark to fail its fractional CTest case")


def prepare(directory: Path, image: str, *, verbose: bool = True) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    repo = directory / "repo"
    repo.mkdir()
    fixture = assets() / "benchmarks" / "cpp_bug_001"
    for filename in SOURCE_FILES:
        shutil.copyfile(fixture / filename, repo / filename)
    for args in (["init", "-q"], ["add", "--", *SOURCE_FILES],
                 ["-c", "user.name=AutoDev Demo", "-c", "user.email=demo@localhost",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Unmodified benchmark"]):
        output(git(repo, "-c", f"core.hooksPath={os.devnull}", *args))
    report(directory, "cpp_bug_001 · scripted replies, no model API calls · Docker, CMake and CTest")
    require_baseline(check_build(directory, "baseline", image, verbose))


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
        elif self.turn == 4:
            action = tool("edit_file", path=self.path, content=CANDIDATE.format(expression=WRONG))
        elif self.turn == 7:
            action = tool("replace_text", path=self.path, old=WRONG, new=FIXED)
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


def repair(directory: Path, image: str, *, verbose: bool = True) -> Agent:
    repo = clean_repository(directory / "repo")
    baseline = json.loads((directory / "baseline.json").read_text(encoding="utf-8"))
    require_baseline(baseline)
    fixture = assets() / "benchmarks" / "cpp_bug_001"
    if (baseline.get("image_id", image) != image
            or any((repo / f).read_bytes() != (fixture / f).read_bytes() for f in SOURCE_FILES)):
        raise RuntimeError("Use the unchanged benchmark and image from --prepare-only.")

    state = AgentState(task=TASK, repository_path=str(repo), max_iterations=8, run_id=directory.name,
                       baseline_result=CommandResult(**baseline))
    agent = Agent(state, ScriptedProvider(), default_tools(image), directory / "run.jsonl", VERIFY,
                  progress=None if verbose else lambda message: print(terminal_text(message), flush=True))
    result = agent.run()
    save_json(directory / "agent-state.json", result.model_dump())
    (directory / "final.diff").write_bytes(agent.context.diff().encode("utf-8"))
    history = [call["result"]["output"] or {} for call in result.tool_history if call["phase"] == Phase.VERIFY]
    for number, command in enumerate(history, 1):
        report(directory, f"Verification {number}, exit {command.get('exit_code')}",
               command.get("stdout", "") + "\n" + command.get("stderr", ""), display=verbose)
    if (result.current_phase != Phase.FINISH or not result.verification_passed
            or [r.get("exit_code") for r in history] != [8, 0] or result.modified_files != ["average.cpp"]):
        raise RuntimeError(f"Repair failed: {result.summary}. Inspect {directory / 'agent-state.json'}")

    independent = CommandResult(**check_build(directory, "independent-verification", image, verbose))
    if independent.exit_code != 0 or independent.timed_out or ctest_problem(independent, state.baseline_result):
        raise RuntimeError("Independent final verification failed")
    summary = (f"cpp_bug_001 verified with scripted replies in {result.iteration} turns.\n"
               f"CTest exits: baseline {baseline['exit_code']}, candidates "
               f"{[r['exit_code'] for r in history]}, independent {independent.exit_code}.\n"
               f"Files changed: {', '.join(result.modified_files)}\n"
               f"Diff: {directory / 'final.diff'}\nRun log: {directory / 'run.jsonl'}")
    (directory / "summary.txt").write_text(summary + "\n", encoding="utf-8")
    report(directory, summary, display=verbose)
    return agent


def demo(build: bool, prepare_only: Path | None = None) -> int:
    if build:
        # Only send the installed Dockerfile, never the user's current directory as a build context.
        try:
            with (assets() / "Dockerfile.sandbox.cpp").open("rb") as recipe:
                subprocess.run(["docker", "build", "--tag", DEFAULT_IMAGE, "-"], stdin=recipe,
                               check=True, timeout=900, env=child_env())
        except (subprocess.SubprocessError, FileNotFoundError) as exc:
            raise ValueError("Sandbox build failed. Check Docker with docker info and review the build output.") from exc
    image = check_image(DEFAULT_IMAGE)
    destination = (prepare_only.resolve() if prepare_only else
                   private_directory(home() / "runs") / uuid4().hex)
    print(terminal_text(f"Demo directory: {destination}"), flush=True)
    prepare(destination, image, verbose=False)
    if prepare_only:
        repo = shlex.quote(str(destination / "repo"))
        print(terminal_text(f"Prepared a failing project. To use your configured model, run "
                            f'autodev run --repo {repo} "Fix calculate_average and preserve the tests"'))
        return 0
    agent = repair(destination, image, verbose=False)
    agent.state.summary = "Scripted demo. Fixed integer division and verified in a fresh container."
    record = RunRecord(state=agent.state, base_commit=agent.context.base_commit, image=DEFAULT_IMAGE,
                       image_id=image, verify_command=CMAKE_VERIFY, suite="CTest", model="scripted",
                       source_repository=agent.state.repository_path)
    record.capture(agent)
    print(f"Verified average.cpp in {agent.state.iteration} scripted turns. "
          f"Review with autodev show {agent.state.run_id[:10]} --diff")
    return 0
