"""Command-line entry point for a verified editing session."""

import argparse
import os
import sys
from difflib import get_close_matches
from io import TextIOWrapper
from pathlib import Path
from uuid import uuid4

from . import __version__
from .agent import Agent
from .config import DEFAULT_IMAGE, Project, Settings, verification
from .demo import demo
from .diagnostics import check_image, doctor
from .json_io import print_json
from .logging import display_text, terminal_text
from .privacy import check_public
from .providers.openai_compatible import model_client
from .records import RunRecord, select_run
from .repository import (
    add_worktree,
    changes,
    clean_repository,
    head,
    remove_unused_worktree,
    repository_root,
)
from .review import history, show
from .sandbox.docker_runner import DockerRunner
from .state import AgentState, CommandResult
from .storage import home, private_directory, workspace_lock
from .tools.registry import default_tools
from .verification import CMAKE_VERIFY as CMAKE_VERIFY
from .verification import Suite, failure_hint, suite_problem
from .workspace import ToolContext


def project_options(args: argparse.Namespace) -> dict:
    return {key: getattr(args, key, None) for key in ("image", "verify_command", "cmake_dir", "max_iterations")}


def _configure_project(settings: Settings, args: argparse.Namespace) -> list[str]:
    options = project_options(args)
    configuring = any(value is not None for value in options.values())
    if not (args.repo or args.reset_project or configuring):
        return []
    repo = repository_root(args.repo or Path.cwd(), discover=args.repo is None)
    if home().resolve().is_relative_to(repo):
        raise ValueError("Keep AutoDev's data directory outside the working tree.")
    saved = [f"Project: {repo}"]
    if args.reset_project:
        settings.projects.pop(str(repo), None)
        saved.append("Cleared previously saved project options.")
    if configuring or not args.reset_project:
        project = settings.project(repo, **options)
        if project.cmake_dir:
            verification(repo, project)
        settings.projects[str(repo)] = project
        saved.append(f"Image: {project.image or DEFAULT_IMAGE} · Model turn limit: {project.max_iterations}")
        saved.append("Verification: " + (project.verify_command or
                     (f"CMake in {project.cmake_dir!r}" if project.cmake_dir else "automatic")))
    return saved


def initialize(args: argparse.Namespace) -> int:
    settings = Settings.load()
    if args.base_url is not None:
        settings.base_url = args.base_url.strip()
    if args.model is not None:
        settings.model = args.model.strip()
    if args.model_timeout is not None:
        settings.model_timeout = args.model_timeout
    saved = _configure_project(settings, args)
    if saved or any(value is not None for value in (args.base_url, args.model, args.model_timeout)):
        settings.save()
    else:
        print("Try autodev demo --build without a model key.")
        print("For project image and verification settings, see autodev init --help.")
    saved.append(f"Local settings: {home() / 'config.json'}")
    overrides = [name for name in ("LLM_BASE_URL", "LLM_MODEL") if name in os.environ]
    if overrides:
        saved.append("Shell values take precedence for " + ", ".join(overrides) + ".")
    print(terminal_text("\n".join(saved)))
    print("API keys are only read from LLM_API_KEY. Repository .env files are never loaded.")
    try:
        provider = settings.provider()
        print(terminal_text(f"Selected model: {provider.model}. Check your project with autodev doctor --repo ."))
    except ValueError as exc:
        print(terminal_text(str(exc)))
    return 0


def saved_run(prefix: str | None) -> RunRecord:
    current = None if prefix else repository_root(Path.cwd(), discover=True)
    record = RunRecord.read(select_run(prefix, repo=current))
    if record.status == "running":
        raise ValueError("This run is still active. Inspect its progress with 'autodev show'.")
    return record


def image_for_run(image: str, saved: RunRecord | None) -> str:
    image_id = check_image(saved.image_id if saved else image)
    if saved and saved.image_id != image_id:
        raise ValueError("The recorded Docker image has changed. Restore it before continuing.")
    return image_id


def verify_only(args: argparse.Namespace) -> int:
    options = project_options(args)
    if args.run and (args.repo or any(value is not None for value in options.values())):
        raise ValueError("--run cannot override the saved repository, command or image.")
    saved = saved_run(args.run) if args.run else None
    reference = None
    target = Path(saved.state.repository_path) if saved else args.repo
    repo = repository_root(target or Path.cwd(), discover=target is None)
    with workspace_lock(repo):
        context = None
        before = None
        if saved:
            context = ToolContext(repo)
            saved.restore(context)
            command, suite, image = saved.verify_command, saved.suite, saved.image
            reference = saved.state.first_suite_result or saved.state.baseline_result
            print(f"Rechecking {saved.state.run_id[:10]} without changing its recorded result.")
        else:
            dirty = changes(repo)
            if "??" in dirty.values():
                raise ValueError("Untracked files cannot be included in verification. "
                                 "Use a clean checkout or 'autodev verify --run ID' for recorded edits.")
            before = head(repo), dirty
            project = Settings.load().project(repo, **options)
            command, suite = verification(repo, project)
            image = project.image or DEFAULT_IMAGE
        runner = DockerRunner(image_for_run(image, saved))
        print(terminal_text(f"Verification in {image}: {command}"), flush=True)
        result = runner.run(["sh", "-lc", command], repository_root=context or repo, timeout=120)
        if context:
            context.check_edits()
        elif result.succeeded and before != (head(repo), changes(repo)):
            raise ValueError("The Git working tree changed during verification. Review it and rerun the check.")
    return _report_verification(suite, result, reference)


def _report_verification(suite: Suite | None, result: CommandResult, reference: CommandResult | None) -> int:
    print(terminal_text((result.stdout + "\n" + result.stderr).strip()))
    if not result.succeeded:
        print("Verification timed out." if result.timed_out else f"Verification failed (exit {result.exit_code}).")
        if hint := failure_hint(suite, result):
            print(hint)
        return 1
    if suite and (problem := suite_problem(suite, result, reference)):
        raise ValueError(problem)
    print("Verification passed (exit 0).")
    return 0


def report(record: RunRecord, agent: Agent, as_json: bool) -> int:
    stored = not agent.report_error or record.save_failed_checkpoint(agent)
    if not stored:
        record.state.summary += " The checkpoint may be stale. Review the working tree manually."
    if as_json:
        details = record.details()
        if not stored:
            details["checkpoint_saved"] = False
        print_json(details)
    else:
        print("\n" + terminal_text(record.summary()))
        if diff := agent.context.diff():
            print("Final diff:\n" + terminal_text(diff[:6000].rstrip()))
            if len(diff) > 6000 and stored and "final.diff" in record.evidence:
                print("Full diff saved in final.diff.")
        if not stored:
            return 1
        print(terminal_text(f"Run record: {record.directory}"))
        short_id = record.state.run_id[:10]
        if record.verified:
            print(f"Review with autodev show {short_id} --diff")
        else:
            print(f"After reviewing the working tree, continue with autodev resume {short_id}")
        if record.source_repository != record.state.repository_path and record.files and "final.diff" in record.evidence:
            print(f"Export the isolated changes with autodev show {short_id} --patch ~/autodev-{short_id}.patch")
    return 0 if record.verified else 1


def _continue_run(agent: Agent, parent: RunRecord) -> None:
    parent.restore(agent.context)
    state = agent.state
    state.plan = parent.state.plan
    state.modified_files = agent.context.changed_files()
    if state.modified_files:
        state.baseline_result = parent.state.baseline_result
        state.first_suite_result = parent.state.first_suite_result
    detail = parent.state.verification_issue or parent.diagnostic()
    agent.feedback = ("Continue the prior task. Read current files before editing. "
                      + display_text(parent.state.summary) + " " + detail)


def _prepare_worktree(source: Path, repo: Path, project: Project) -> tuple[str, Suite | None]:
    private_directory(repo.parent)
    add_worktree(source, repo)
    try:
        return verification(clean_repository(repo), project)
    except (OSError, ValueError, KeyboardInterrupt):
        remove_unused_worktree(source, repo)
        raise


def run(args: argparse.Namespace) -> int:
    settings = Settings.load()
    run_id = uuid4().hex
    parent = None
    isolated = args.command == "run" and args.worktree
    if args.command == "resume":
        parent = saved_run(args.id)
        if parent.verified:
            raise ValueError("This task was already verified. Review it with 'autodev show'.")
        if parent.scripted:
            raise ValueError("Restart this scripted demo with 'autodev demo'. It does not use the model API.")
        source = Path(parent.source_repository)
        repo = repository_root(Path(parent.state.repository_path))
        task = parent.state.task
        budget = parent.state.max_iterations if args.max_iterations is None else args.max_iterations
        project = Project(image=parent.image)
    else:
        source = repository_root(args.repo or Path.cwd(), discover=args.repo is None)
        if home().resolve().is_relative_to(source):
            raise ValueError("Keep AutoDev's data directory outside the working tree.")
        repo = home() / "worktrees" / run_id if isolated else source
        task = args.task if args.task is not None else args.request
        project = settings.project(source, **project_options(args))
        budget = project.max_iterations
    image = project.image or DEFAULT_IMAGE
    if not task.strip():
        raise ValueError('Describe the change, for example autodev run "Fix the failing tests".')
    if budget < 1:
        raise ValueError("Use a positive --max-iterations.")
    check_public((task, str(source), str(repo), parent.verify_command if parent else None), "the task or project")

    def progress(message: str) -> None:
        if not args.json:
            print(terminal_text(message), flush=True)

    with workspace_lock(repo, run_id), model_client() as client:
        if parent:
            check = parent.verify_command, parent.suite
        elif isolated:
            check = None  # Create a checkout only after the provider and image are available.
        else:
            check = verification(clean_repository(repo), project)
        provider = settings.provider(client, on_retry=progress)
        image_id = image_for_run(image, parent)
        if check is None:
            check = _prepare_worktree(source, repo, project)
            progress(f"Isolated at HEAD from {source}. Uncommitted changes are not included.")
        verify, suite = check
        state = AgentState(task=task, repository_path=str(repo), max_iterations=budget, run_id=run_id)
        record = RunRecord(state=state, base_commit="", image=image, image_id=image_id,
                           verify_command=verify, suite=suite,
                           source_repository=str(source), model=provider.model,
                           usage=provider.usage, parent_id=parent.state.run_id if parent else None)
        agent = Agent(state, provider, default_tools(image=image_id), record.directory / "run.jsonl",
                      ["sh", "-lc", verify], progress=progress, suite=suite,
                      checkpoint=record.capture)
        record.base_commit = agent.context.base_commit
        if parent:
            _continue_run(agent, parent)
        private_directory(record.directory)
        progress(f"Repository: {repo}\nVerification in {image}: {verify}\nRun record: {record.directory}")
        agent.run()
        return report(record, agent, args.json)


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        # A partial option must not accidentally override the verification command.
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message: str):
        if "--api-key" in message or "--api_key" in message:
            message = "Set LLM_API_KEY in your shell. Do not put credentials in command-line arguments."
        elif message.startswith("unrecognized arguments:"):
            first = message.split(":", 1)[1].strip().split(" ", 1)[0].split("=", 1)[0]
            message = f"Unknown option {first}." if first.startswith("-") else "Unexpected argument. Quote the task."
        raise _UsageError(f"{message.rstrip('.')}. Try '{self.prog} --help'.")


def _nonempty(value: str) -> str:
    # An unset shell variable must never select the current project or latest task.
    if not value:
        raise argparse.ArgumentTypeError("provide a non-empty value or omit the argument")
    return value


def _path_arg(value: str) -> Path:
    return Path(_nonempty(value))


def _parse(argv: list[str]) -> argparse.Namespace | None:
    # POSIX may expose undecodable bytes as surrogates. Reject them before
    # a worktree is created for a task that cannot be saved or sent as JSON.
    try:
        for value in argv:
            value.encode("utf-8")
    except UnicodeEncodeError:
        raise _UsageError("Use valid UTF-8 for command arguments and paths.") from None
    parser = _Parser(
        prog="autodev", description="Edit a local Git repository and verify changes in Docker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Try a scripted repair without a model key\n  autodev demo --build\n\n'
               'In a configured project\n  autodev run "Fix the failing tests"\n  autodev show --diff',
    )
    parser.add_argument("-V", "--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="Show installed version")
    example = commands.add_parser("demo", help="Run a scripted C++ repair with real Docker checks, no API key")
    example.add_argument("--build", action="store_true", help="Build the bundled C++ sandbox image first")
    example.add_argument("--prepare", type=_path_arg, metavar="DIR",
                         help="Only create and check a failing fixture in a new directory")
    health = commands.add_parser("doctor", help="Check Git, Docker, image and model settings")
    health.add_argument("--image", help="Check a specific local sandbox image")
    health.add_argument("--repo", type=_path_arg, help="Also check a Git project and its verification settings")
    health.add_argument("--require-model", action="store_true", help="Fail if model settings are missing")
    init = commands.add_parser("init", help="Show setup guidance or save model and project defaults")
    init.add_argument("--base-url", help="Global OpenAI-compatible endpoint (no credentials)")
    init.add_argument("--model", help="Global model ID")
    init.add_argument("--model-timeout", type=int, help="Model read timeout in seconds (default 60)")
    init.add_argument("--reset-project", action="store_true",
                      help="Clear this project's defaults before saving any new options")
    verify = commands.add_parser("verify", help="Run the project's checks in Docker without calling a model")
    verify.add_argument("--run", metavar="ID", type=_nonempty,
                        help="Recheck a saved task and its new files with the original image")
    task = commands.add_parser("run", help="Run one verified editing task")
    request = task.add_mutually_exclusive_group()
    request.add_argument("request", nargs="?", metavar="TASK", help="Natural-language development task")
    request.add_argument("--task", help="Alternative to the positional task")
    for command in (init, task, verify):
        command.add_argument("--repo", type=_path_arg, help="Git working tree root (default: current project)")
        command.add_argument("--image", help="Local Docker image with the project toolchain")
        check = command.add_mutually_exclusive_group()
        check.add_argument("--verify-command", help="Shell command inside the sandbox")
        check.add_argument("--cmake-dir", help="CMake source directory relative to the Git root")
    for command in (init, task):
        command.add_argument("--max-iterations", type=int, help="Maximum model turns (default 16)")
    task.add_argument("--json", action="store_true", help="Print only the machine-readable result")
    task.add_argument("--worktree", action="store_true", help="Edit a detached copy of HEAD, leaving local changes out")
    recent = commands.add_parser("history", help="List recent runs across projects")
    recent.add_argument("--limit", type=int, default=10, help="Number of recent runs (default 10)")
    recent.add_argument("--repo", type=_path_arg, help="Filter by project (use . from any subdirectory)")
    recent.add_argument("--json", action="store_true", help="Print a JSON array of runs")
    inspect = commands.add_parser("show", help="Review the latest run or a unique ID prefix")
    inspect.add_argument("id", nargs="?", type=_nonempty,
                         help="Unique ID prefix, 4 or more characters (default: latest overall)")
    evidence = inspect.add_mutually_exclusive_group()
    evidence.add_argument("--diff", action="store_true", help="Display the changes")
    evidence.add_argument("--verification", action="store_true", help="Display recorded verification output")
    evidence.add_argument("--patch", type=_path_arg, metavar="FILE", help="Export the exact patch to a new file")
    evidence.add_argument("--json", action="store_true", help="Print task details and verification status as JSON")
    resume = commands.add_parser("resume", help="Continue a failed or interrupted run after checking the working tree")
    resume.add_argument("id", nargs="?", type=_nonempty,
                         help="Unique run ID prefix (default: latest in this project)")
    resume.add_argument("--max-iterations", type=int, help="Fresh model turn budget")
    resume.add_argument("--json", action="store_true", help="Print only the machine-readable result")
    if not argv:
        parser.print_help()
        return None
    if not argv[0].startswith("-") and argv[0] not in commands.choices:
        matches = get_close_matches(argv[0], commands.choices, n=1)
        parser.error("Unknown command." + (f" Did you mean 'autodev {matches[0]}'?" if matches else ""))
    args = parser.parse_args(argv)
    if args.command == "run" and args.task is None and args.request is None:
        task.error('Provide a task, for example autodev run "Fix the failing tests".')
    return args


def _dispatch(argv: list[str]) -> int:
    try:
        args = _parse(argv)
    except _UsageError as exc:
        if "--json" in argv:
            print_json({"error": terminal_text(str(exc))})
        else:
            print(terminal_text(f"AutoDev: {exc}"), file=sys.stderr)
        return 2
    if args is None:
        return 0
    if args.command == "version":
        print(__version__)
        return 0
    try:
        if args.command == "demo":
            return demo(args.build, args.prepare)
        if args.command == "doctor":
            return doctor(args.image, args.repo, args.require_model)
        if args.command == "init":
            return initialize(args)
        if args.command == "verify":
            return verify_only(args)
        if args.command == "history":
            return history(args.limit, args.repo, args.json)
        if args.command == "show":
            return show(args.id, diff=args.diff, verification=args.verification, patch=args.patch, as_json=args.json)
        return run(args)
    except BrokenPipeError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        if getattr(args, "json", False):
            print_json({"error": terminal_text(str(exc))})
        else:
            print(terminal_text(f"AutoDev: {exc}"), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("AutoDev interrupted.", file=sys.stderr)
        return 130


def app(argv: list[str] | None = None) -> int:
    if argv is not None:
        return _dispatch(argv)
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    try:
        try:
            return _dispatch(sys.argv[1:])
        finally:
            sys.stdout.flush()
    except BrokenPipeError:
        # A reader such as head closed early. Prevent a second flush at Python shutdown.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1


if __name__ == "__main__":
    sys.exit(app())
