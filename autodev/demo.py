"""Replay a failed repair, a correction and a fresh Docker verification without model credentials."""

import json
import os
import shlex
import shutil
import subprocess
import time
from importlib.metadata import files
from pathlib import Path
from uuid import uuid4

from .agent import Agent
from .config import DEFAULT_IMAGE
from .diagnostics import check_image, checked
from .feedback import diagnosis
from .json_io import parse_object
from .logging import display_text, terminal_text
from .privacy import child_env
from .records import RunRecord
from .repository import clean_repository, git, output
from .sandbox.docker_runner import DockerRunner
from .state import AgentState, CommandResult, Phase
from .storage import atomic_write, home, private_directory, read_data, workspace_lock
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
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def report(directory: Path, title: str, details: str = "", *, verbose: bool = True,
           display: bool = True) -> None:
    message = (title + "\n" + details).rstrip()
    if display:
        print(terminal_text(message if verbose else title), flush=True)
    with (directory / "report.txt").open("a", encoding="utf-8") as stream:
        print(message, file=stream)


def check_build(directory: Path, label: str, image: str, verbose: bool) -> CommandResult:
    result = DockerRunner(image).run(VERIFY, repository_root=directory / "repo", timeout=120)
    evidence = {**result.model_dump(), "image_id": image}
    save_json(directory / f"{label}.json", evidence)
    counts = ctest_summary(result.stdout) or result.stderr[-500:]
    report(directory, f"{label}: exit {result.exit_code} · {counts}",
           result.stdout + "\n" + result.stderr, verbose=verbose)
    return result


def require_baseline(result: CommandResult) -> None:
    if (result.exit_code != 8 or result.timed_out
            or "fractional: expected 1.5, got 1" not in result.stdout):
        detail = diagnosis(result)
        raise RuntimeError(f"Expected a failing fractional CTest case. {detail or 'Check the sandbox image.'}")


def _checkout(directory: Path) -> None:
    fixture = assets() / "benchmarks" / "cpp_bug_001"
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    repo = directory / "repo"
    repo.mkdir()
    for filename in SOURCE_FILES:
        shutil.copyfile(fixture / filename, repo / filename)
    # A user's global *.txt ignore may otherwise hide the bundled CMakeLists.txt.
    for args in (["init", "-q"], ["add", "--force", "--", *SOURCE_FILES],
                 ["-c", "user.name=AutoDev Demo", "-c", "user.email=demo@localhost",
                  "-c", "commit.gpgsign=false", "commit", "-qm", "Unmodified benchmark"]):
        output(git(repo, "-c", f"core.hooksPath={os.devnull}", *args))
    report(directory, "cpp_bug_001 · scripted replies, no model API calls · Docker, CMake and CTest")


def prepare(directory: Path, image: str, *, verbose: bool = True) -> None:
    _checkout(directory)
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
            require_baseline(CommandResult.model_validate(state["test_result"]))
            action = {"action": "plan", "items": ["CTest still reports 1. Accumulate in double before division"]}
        else:
            raise RuntimeError("Script exhausted before verified completion")
        return json.dumps(action)


def _agent(directory: Path, image: str, *, verbose: bool) -> Agent:
    repo = clean_repository(directory / "repo")
    state = AgentState(task=TASK, repository_path=str(repo), max_iterations=8, run_id=directory.name)
    return Agent(state, ScriptedProvider(), default_tools(image), directory / "run.jsonl", VERIFY,
                 progress=None if verbose else lambda message: print(terminal_text(message), flush=True))


def _replay(agent: Agent, directory: Path, *, verbose: bool) -> list[int | None]:
    result = agent.run()
    if verbose:
        save_json(directory / "agent-state.json", result.model_dump())
        atomic_write(directory / "final.diff", agent.context.diff())
    history = [call["result"]["output"] or {} for call in result.tool_history if call["phase"] == Phase.VERIFY]
    for number, command in enumerate(history, 1):
        report(directory, f"Verification {number}, exit {command.get('exit_code')}",
               command.get("stdout", "") + "\n" + command.get("stderr", ""), display=verbose)
    exits = [r.get("exit_code") for r in history]
    if (result.current_phase != Phase.FINISH or not result.verification_passed
            or exits != [8, 0] or result.modified_files != ["average.cpp"]):
        raise RuntimeError(f"Repair failed: {result.summary or 'Unexpected benchmark results.'}")
    return exits


def _require_final(independent: CommandResult, state: AgentState) -> None:
    issue = (ctest_problem(independent, state.baseline_result) if independent.succeeded
             else diagnosis(independent) or "Check the sandbox image.")
    if issue:
        raise RuntimeError(f"Independent verification failed (exit {independent.exit_code}). {issue}")


def repair(directory: Path, image: str) -> Agent:
    """Second stage of the original standalone script."""
    repo = directory / "repo"
    outputs = ("agent-state.json", "run.jsonl", "final.diff", "independent-verification.json", "summary.txt")
    if repo.is_symlink() or repo.is_junction() or any(os.path.lexists(directory / name) for name in outputs):
        raise ValueError("Use a separate --prepare-only directory without existing repair outputs or links.")
    read_data(directory / "report.txt")  # Never append to a linked report from a different directory.
    agent = _agent(directory, image, verbose=True)
    try:
        saved = parse_object(read_data(directory / "baseline.json"))
        baseline = CommandResult.model_validate(saved)
    except (ValueError, RecursionError):
        raise RuntimeError("Invalid baseline.json. Run --prepare-only in a new directory.") from None
    require_baseline(baseline)
    fixture = assets() / "benchmarks" / "cpp_bug_001"
    if (saved.get("image_id", image) != image
            or any(read_data(repo / f) != (fixture / f).read_bytes() for f in SOURCE_FILES)):
        raise RuntimeError("Use the unchanged benchmark and image from --prepare-only.")
    agent.state.baseline_result = baseline
    exits = _replay(agent, directory, verbose=True)
    independent = check_build(directory, "independent-verification", image, True)
    _require_final(independent, agent.state)
    summary = (f"cpp_bug_001 verified with scripted replies in {agent.state.iteration} turns.\n"
               f"CTest exits: baseline {baseline.exit_code}, candidates {exits}, independent {independent.exit_code}.\n"
               f"Files changed: {', '.join(agent.state.modified_files)}\n"
               f"Diff: {directory / 'final.diff'}\nRun log: {directory / 'run.jsonl'}")
    atomic_write(directory / "summary.txt", summary + "\n")
    report(directory, summary)
    return agent


def _recorded_demo(directory: Path, image: str) -> None:
    """Publish the outcome only after the independent check in a fourth container."""
    agent = _agent(directory, image, verbose=False)
    state = agent.state
    record = RunRecord(state=state, base_commit=agent.context.base_commit, image=DEFAULT_IMAGE,
                       image_id=image, verify_command=CMAKE_VERIFY, suite="CTest", model="scripted",
                       source_repository=state.repository_path)
    started_at, started = time.time(), time.monotonic()
    state.started_at = started_at
    state.activity = "Running the demo baseline"
    independent = None

    def checkpoint(current: Agent) -> None:
        if state.final_status == "pending":
            state.started_at = started_at
            if state.verification_passed:
                state.activity = "Running independent verification in a fresh container"
            record.capture(current)

    agent.checkpoint = checkpoint
    try:
        record.capture(agent)
        state.baseline_result = check_build(directory, "baseline", image, False)
        require_baseline(state.baseline_result)
        _replay(agent, directory, verbose=False)
        independent = check_build(directory, "independent-verification", image, False)
        _require_final(independent, state)
        state.summary = "Scripted demo. Fixed integer division and verified in a fresh container."
    except (ValueError, OSError, RuntimeError, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt) or state.final_status == "interrupted"
        state.final_status = "interrupted" if interrupted else "failed"
        state.verification_passed = False
        state.failure_phase = state.failure_phase or Phase.VERIFY
        state.current_phase = Phase.FAILED
        state.summary = display_text(str(exc) or "Demo interrupted.")
        if independent:
            state.verification_issue = state.summary
        raise
    finally:
        state.started_at, state.finished_at = started_at, time.time()
        state.duration_seconds = round(time.monotonic() - started, 4)
        state.activity = state.summary
        record.capture(agent, independent=independent)
        if agent.logger:
            agent.logger.event(phase=state.current_phase.value, event="demo_end", iteration=state.iteration,
                               message=state.summary, status=state.final_status, verified=record.verified)
    print(f"Verified average.cpp in {state.iteration} scripted turns. "
          f"Review with autodev show {state.run_id[:10]} --diff")


def demo(build: bool, prepare_only: Path | None = None) -> int:
    if prepare_only and os.path.lexists(prepare_only):
        raise ValueError("Choose a new --prepare directory that does not already exist.")
    # Check the fixture's prerequisite before downloading an image or reserving a run ID.
    checked(["git", "--version"])
    if build:
        # Only send the installed Dockerfile, never the user's current directory as a build context.
        with (assets() / "Dockerfile.sandbox.cpp").open("rb") as recipe:
            try:
                subprocess.run(["docker", "build", "--tag", DEFAULT_IMAGE, "-"], stdin=recipe,
                               check=True, timeout=900, env=child_env())
            except FileNotFoundError as exc:
                raise ValueError("Install Docker Desktop or Docker Engine and ensure docker is on PATH.") from exc
            except subprocess.SubprocessError as exc:
                raise ValueError("Sandbox build failed. Start Docker, run docker info and review the build output.") from exc
    image = check_image(DEFAULT_IMAGE)
    destination = (prepare_only.resolve() if prepare_only else
                   private_directory(home() / "runs") / uuid4().hex)
    print(terminal_text(f"Demo directory: {destination}"), flush=True)
    if prepare_only:
        prepare(destination, image, verbose=False)
        repo = shlex.quote(str(destination / "repo"))
        print(terminal_text(f"Prepared a failing project. To use your configured model, run "
                            f'autodev run --repo {repo} "Fix calculate_average and preserve the tests"'))
        return 0
    with workspace_lock(destination / "repo", destination.name):
        _checkout(destination)
        _recorded_demo(destination, image)
    return 0
