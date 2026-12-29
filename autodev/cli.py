"""Command-line entry point for a verified editing session."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx

from . import __version__
from .agent import Agent
from .feedback import diagnosis
from .logging import display_text, terminal_text
from .providers.openai_compatible import OpenAICompatibleProvider
from .records import RunRecord, select_run
from .repository import clean_repository, repository_root
from .review import history, show
from .state import AgentState
from .storage import private_directory, workspace_lock
from .tools.registry import default_tools
from .verification import CMAKE_VERIFY

DEFAULT_IMAGE = "autodev-cpp-sandbox:latest"
MODEL_SETTINGS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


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


def report(record: RunRecord, agent: Agent, as_json: bool) -> int:
    if as_json:
        print(json.dumps(record.details(), ensure_ascii=False))
    else:
        print("\n" + terminal_text(record.summary()))
        if record.state.test_result and not record.verified:
            print(terminal_text(diagnosis(record.state.test_result)))
        if diff := agent.context.diff():
            print("Final diff:\n" + terminal_text(diff[:6000].rstrip()))
            if len(diff) > 6000:
                print("Full diff saved in final.diff.")
        print(terminal_text(f"Run record: {record.directory}"))
        short_id = record.state.run_id[:10]
        if record.verified:
            print(f"Review with autodev show {short_id} --diff")
        else:
            print(f"After reviewing the working tree, continue with autodev resume {short_id}")
    return 0 if record.verified else 1


def run(args: argparse.Namespace) -> int:
    parent = None
    if args.command == "resume":
        current = None if args.id else repository_root(Path.cwd(), discover=True)
        parent = RunRecord.read(select_run(args.id, repo=current))
        if parent.status == "running":
            raise ValueError("This run is still active. Inspect its progress with 'autodev show'.")
        if parent.verified:
            raise ValueError("This task was already verified. Review it with 'autodev show'.")
        repo = repository_root(Path(parent.state.repository_path))
        task, verify, image = parent.state.task, parent.verify_command, parent.image
        budget = parent.state.max_iterations if args.max_iterations is None else args.max_iterations
    else:
        repo = repository_root(args.repo or Path.cwd(), discover=args.repo is None)
        task = args.task if args.task is not None else args.request
        verify = args.verify_command
        if verify is None and (repo / "CMakeLists.txt").is_file():
            verify = CMAKE_VERIFY
        image, budget = args.image, args.max_iterations
    if not task.strip() or budget < 1:
        raise ValueError("Provide a task and a positive --max-iterations.")
    if not verify or not verify.strip():
        raise ValueError("Supply --verify-command with a build/test command for this repository.")

    def progress(message: str) -> None:
        if not args.json:
            print(terminal_text(message), flush=True)

    run_id = uuid4().hex
    with workspace_lock(repo, run_id), httpx.Client() as client:
        if not parent:
            clean_repository(repo)
        missing = [key for key in MODEL_SETTINGS if not os.environ.get(key, "").strip()]
        if missing:
            raise ValueError("Set model environment variables: " + ", ".join(missing))
        provider = OpenAICompatibleProvider(os.environ["LLM_BASE_URL"], os.environ["LLM_API_KEY"],
                                            os.environ["LLM_MODEL"], client, on_retry=progress)
        image_id = check_image(parent.image_id if parent else image)
        if parent and parent.image_id != image_id:
            raise ValueError("The recorded Docker image has changed. Restore it before resuming.")
        state = AgentState(task=task, repository_path=str(repo), max_iterations=budget, run_id=run_id)
        record = RunRecord(state=state, base_commit="", image=image, image_id=image_id,
                           verify_command=verify, compare_ctest=parent.compare_ctest if parent else verify == CMAKE_VERIFY,
                           source_repository=parent.source_repository if parent else str(repo), model=provider.model,
                           usage=provider.usage, parent_id=parent.state.run_id if parent else None)
        agent = Agent(state, provider, default_tools(image=image_id), record.directory / "run.jsonl",
                      ["sh", "-lc", verify], progress=progress, compare_ctest=record.compare_ctest,
                      checkpoint=record.capture)
        record.base_commit = agent.context.base_commit
        if parent:
            agent.context.restore(parent.base_commit, parent.files)
            state.plan = parent.state.plan
            state.modified_files = agent.context.changed_files()
            if state.modified_files:
                state.baseline_result = parent.state.baseline_result
            previous = diagnosis(parent.state.test_result) if parent.state.test_result else ""
            agent.feedback = ("Continue the prior task. Read current files before editing. "
                              + display_text(parent.state.summary) + " " + previous)
        private_directory(record.directory)
        progress(f"Repository: {repo}\nVerification in {image}: {verify}\nRun record: {record.directory}")
        agent.run()
        return report(record, agent, args.json)


def app(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autodev", description="Edit a local Git repository and verify changes in Docker.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Show installed version")
    health = commands.add_parser("doctor", help="Check Git, Docker, image and model settings")
    health.add_argument("--image", default=DEFAULT_IMAGE)
    task = commands.add_parser("run", help="Run one verified editing task")
    request = task.add_mutually_exclusive_group(required=True)
    request.add_argument("request", nargs="?", help="Natural-language development task")
    request.add_argument("--task", help="Alternative to the positional task")
    task.add_argument("--repo", type=Path, help="Clean Git working tree root (default: current project)")
    task.add_argument("--max-iterations", type=int, default=16, help="Maximum model calls (default 16)")
    task.add_argument("--verify-command", help="Build/test shell command inside the container (CMake/CTest by default for CMake)")
    task.add_argument("--image", default=DEFAULT_IMAGE, help="Local Docker image containing the project's toolchain")
    task.add_argument("--json", action="store_true", help="Print only the machine-readable result")
    recent = commands.add_parser("history", help="List recent runs across projects")
    recent.add_argument("--limit", type=int, default=10)
    recent.add_argument("--repo", type=Path, help="Filter by project root")
    recent.add_argument("--json", action="store_true")
    inspect = commands.add_parser("show", help="Review the latest run or a unique ID prefix")
    inspect.add_argument("id", nargs="?")
    evidence = inspect.add_mutually_exclusive_group()
    evidence.add_argument("--diff", action="store_true", help="Display the changes")
    evidence.add_argument("--verification", action="store_true", help="Display recorded verification output")
    evidence.add_argument("--patch", type=Path, metavar="FILE", help="Export the exact patch to a new file")
    evidence.add_argument("--json", action="store_true")
    resume = commands.add_parser("resume", help="Continue a failed or interrupted run after checking the working tree")
    resume.add_argument("id", nargs="?", help="Unique run ID prefix (default: latest in this project)")
    resume.add_argument("--max-iterations", type=int, help="Fresh model turn budget")
    resume.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "doctor":
        return doctor(args.image)
    try:
        if args.command == "history":
            return history(args.limit, args.repo, args.json)
        if args.command == "show":
            return show(args.id, diff=args.diff, verification=args.verification, patch=args.patch, as_json=args.json)
        return run(args)
    except (ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": terminal_text(str(exc))}, ensure_ascii=False))
        else:
            print(terminal_text(f"AutoDev: {exc}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(app())
