"""Command-line entry point for a verified editing session."""

import argparse
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from . import __version__
from .agent import Agent
from .logging import display_text
from .providers.openai_compatible import OpenAICompatibleProvider
from .state import AgentState, Phase
from .tools.registry import default_tools
from .verification import CMAKE_VERIFY, ctest_summary

DEFAULT_IMAGE = "autodev-cpp-sandbox:latest"
MODEL_SETTINGS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


def terminal_text(value: str) -> str:
    # Source files and compiler output may contain terminal control sequences.
    return "".join(c for c in value if c.isprintable() or c in "\n\t")


def checked(command: list[str], cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=20)
    except FileNotFoundError as exc:
        raise ValueError(f"Install {command[0]} and ensure it is on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{command[0]} did not respond within 20 seconds.") from exc
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"{command[0]} exited {result.returncode}")
    return result.stdout


def clean_repository(path: Path) -> Path:
    repo = path.resolve()
    if not repo.is_dir():
        raise ValueError(f"Repository directory does not exist: {repo}")
    git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"]
    root = checked([*git, "rev-parse", "--show-toplevel"], repo).rstrip("\r\n")
    if Path(root).resolve() != repo:
        raise ValueError(f"Choose the Git working tree root: {root}")
    status = checked([*git, "status", "--porcelain", "--untracked-files=all",
                      "--ignore-submodules=none"], repo)
    if status:
        raise ValueError("Working tree has existing changes. Use a clean checkout.\n"
                         + status[:2000].rstrip())
    flags = checked([*git, "ls-files", "-v", "-z"], repo)
    if any(row and (row[0].islower() or row[0] == "S") for row in flags.split("\0")):
        raise ValueError("Use a full checkout without hidden index changes "
                         "(assume-unchanged or skip-worktree).")
    return repo


def check_image(image: str) -> str:
    if not image.strip() or image.startswith("-"):
        raise ValueError("Provide a Docker image name.")
    try:
        return checked(["docker", "image", "inspect", "--format", "{{.Id}}", image]).strip()
    except ValueError as exc:
        raise ValueError(f"Docker image {image}: {exc}. Check the engine and build the image.") from exc


def doctor(image: str) -> int:
    print(f"Python {sys.version.split()[0]}")
    failures = 0
    for name, probe in [
        ("Git", lambda: checked(["git", "--version"]).strip()),
        ("Docker Engine", lambda: checked(["docker", "info", "--format", "{{.ServerVersion}}"]).strip()),
        ("Sandbox image", lambda: check_image(image)),
    ]:
        try:
            print(f"{name}: {probe()}")
        except (OSError, ValueError) as exc:
            print(f"{name}: {exc}")
            failures += 1
    missing = [key for key in MODEL_SETTINGS if not os.environ.get(key)]
    print("Model configuration: " + ("missing " + ", ".join(missing) if missing else "present"))
    return int(bool(failures))


def report(agent: Agent, directory: Path, verify_command: str) -> int:
    state = agent.state
    verified = state.current_phase == Phase.FINISH and state.verification_passed
    diff = agent.context.diff()
    paths = agent.context.changed_files()
    (directory / "final.diff").write_bytes(diff.encode("utf-8"))
    test = state.test_result
    verification = "no result for the current edits"
    if test is not None:
        verification = "timed out" if test.timed_out else f"exit {test.exit_code}"
    if state.verification_issue:
        verification += " rejected: " + state.verification_issue
    checks = [call for call in state.tool_history if call.get("phase") == Phase.VERIFY]
    if checks or state.baseline_result:
        with (directory / "verification.txt").open("w", encoding="utf-8") as log:
            if state.baseline_result:
                baseline = state.baseline_result
                print(f"Baseline: exit {baseline.exit_code}", baseline.stdout, baseline.stderr, sep="\n", file=log)
            for number, call in enumerate(checks, 1):
                result = call["result"]
                command = result["output"] or {}
                print(f"Verification {number}: exit {command.get('exit_code')}, "
                      f"timed out: {command.get('timed_out', False)}", file=log)
                print(command.get("stdout", ""), command.get("stderr") or result["error"] or "",
                      sep="\n", file=log)
                if call.get("verification_issue"):
                    print("Rejected:", call["verification_issue"], file=log)
    phase = state.failure_phase or state.current_phase
    lines = [
        "Task completed" if verified else f"Task failed during {phase.value}",
        f"{'Model summary' if verified else 'Reason'}: {display_text(state.summary or state.final_status)}",
        f"Model turns: {state.iteration}/{state.max_iterations}",
        f"Verification: {verification} ({state.verification_runs} system runs)",
        f"Files modified ({len(paths)}): {', '.join(paths) or '(none)'}",
    ]
    if state.baseline_result:
        lines.append("Before edits: " + (ctest_summary(state.baseline_result.stdout)
                                         or f"exit {state.baseline_result.exit_code}"))
    if test and (counts := ctest_summary(test.stdout)):
        lines.append("CTest: " + counts)
    if not verified and paths:
        lines.append("Unfinished changes remain in the working tree for review.")
    summary = "\n".join(lines)
    (directory / "summary.txt").write_text(
        f"Repository: {state.repository_path}\nVerification command: {verify_command}\n{summary}\n",
        encoding="utf-8")
    print("\n" + terminal_text(summary))
    if test and not verified:
        print(terminal_text((test.stdout + "\n" + test.stderr).strip()[-2000:]))
    if diff:
        print("Final diff:\n" + terminal_text(diff[:6000].rstrip()))
        if len(diff) > 6000:
            print("Full diff saved in final.diff.")
    print(terminal_text(f"Run record: {directory}"))
    return 0 if verified else 1


def run(args: argparse.Namespace) -> int:
    repo = clean_repository(args.repo)
    if not args.task.strip() or args.max_iterations < 1:
        raise ValueError("Provide a task and a positive --max-iterations.")
    verify = args.verify_command
    if verify is None and (repo / "CMakeLists.txt").is_file():
        verify = CMAKE_VERIFY
    if not verify or not verify.strip():
        raise ValueError("Supply --verify-command with a build/test command for this repository.")
    missing = [key for key in MODEL_SETTINGS if not os.environ.get(key, "").strip()]
    if missing:
        raise ValueError("Set model environment variables: " + ", ".join(missing))
    image_id = check_image(args.image)
    provider = OpenAICompatibleProvider(os.environ["LLM_BASE_URL"], os.environ["LLM_API_KEY"],
                                        os.environ["LLM_MODEL"])
    directory = (Path.home() / ".autodev" / "runs" / uuid4().hex).resolve()
    if directory.is_relative_to(repo):
        raise ValueError("The repository contains the run-record directory. Use a separate checkout.")
    directory.mkdir(mode=0o700, parents=True)
    print(terminal_text(f"Repository: {repo}\nVerification in {args.image}: {verify}\nRun record: {directory}"),
          flush=True)
    state = AgentState(task=args.task, repository_path=str(repo), max_iterations=args.max_iterations)
    agent = Agent(state, provider, default_tools(image=image_id), directory / "run.jsonl",
                  ["sh", "-lc", verify], progress=lambda message: print(message, flush=True))
    agent.run()
    return report(agent, directory, verify)


def app(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autodev", description="Edit a local Git repository and verify changes in Docker.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Show installed version")
    health = commands.add_parser("doctor", help="Check Git, Docker, image and model settings")
    health.add_argument("--image", default=DEFAULT_IMAGE)
    task = commands.add_parser("run", help="Run one verified editing task")
    task.add_argument("--repo", type=Path, required=True, help="Clean Git working tree root")
    task.add_argument("--task", required=True, help="Natural-language development task")
    task.add_argument("--max-iterations", type=int, default=16, help="Maximum model calls (default 16)")
    task.add_argument("--verify-command", help="Build/test shell command inside the container (CMake/CTest by default for CMake)")
    task.add_argument("--image", default=DEFAULT_IMAGE, help="Local Docker image containing the project's toolchain")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "doctor":
        return doctor(args.image)
    try:
        return run(args)
    except (ValueError, OSError) as exc:
        print(terminal_text(f"AutoDev: {exc}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(app())
