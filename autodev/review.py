"""Read-only commands for browsing results and exporting a patch."""

import hashlib
import os
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from .logging import display_text, print_json, terminal_text
from .records import RunRecord, run_directories, select_run
from .repository import repository_root
from .storage import read_data


def _evidence(directory: Path, name: str) -> bytes:
    data = read_data(directory / name)
    checkpoint = directory / "run.json"
    if checkpoint.exists() or checkpoint.is_symlink():
        expected = RunRecord.read(directory).evidence.get(name)
        if not expected or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"{name} differs from the checkpoint. Review the run directory manually.")
    return data


def history(limit: int, repo: Path | None, as_json: bool) -> int:
    if limit < 1:
        raise ValueError("Use --limit with a positive number of runs.")
    if repo is not None:
        repo = repo.expanduser().resolve()
        # Archived runs remain readable by their exact path after a project is removed.
        with suppress(OSError, ValueError):
            repo = repository_root(repo, discover=True)
    rows = []
    for directory in run_directories():
        try:
            record = RunRecord.read(directory)
            if repo and str(repo) not in (record.state.repository_path, record.source_repository):
                continue
            row = record.overview()
        except (OSError, ValueError):
            if repo:
                continue
            legacy = not (directory / "run.json").exists() and (directory / "summary.txt").is_file()
            row = {"id": directory.name, "status": "legacy" if legacy else "unreadable"}
        rows.append(row)
        if len(rows) == limit:
            break
    if as_json:
        print_json(rows)
    elif not rows:
        print("No runs yet. Start with autodev run \"describe a change\".")
    else:
        for row in rows:
            started = row.get("started_at")
            when = datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M") if started else " " * 16
            project = Path(row.get("source_repository", "")).name
            if row.get("scripted"):
                project = "demo [scripted]"
            elif row.get("source_repository") != row.get("repository"):
                project += " [worktree]"
            task = display_text(row.get("task", ""), 80)
            print(terminal_text(f"{row['id'][:10]}  {when}  {row['status']:11}  {project}  {task}".rstrip()))
        print("Inspect a run with autodev show <id>.")
    return 0


def show(prefix: str | None, *, diff: bool, verification: bool, patch: Path | None, as_json: bool) -> int:
    directory = select_run(prefix)
    if as_json:
        print_json(RunRecord.read(directory).details())
    elif patch:
        data = _evidence(directory, "final.diff")
        if not data:
            raise ValueError("This run has no changes to export.")
        try:
            fd = os.open(patch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise ValueError(f"Patch destination already exists: {patch}. Choose a new path.") from exc
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        print(terminal_text(f"Patch saved to {patch}"))
    elif diff or verification:
        path = directory / ("final.diff" if diff else "verification.txt")
        if verification and not path.exists():
            raise ValueError("No system verification has been recorded for this run.")
        data = _evidence(directory, path.name).decode("utf-8", errors="replace")
        print(terminal_text(data) or "No changes.", end="" if data.endswith("\n") else "\n")
    else:
        if (directory / "run.json").exists():
            summary = RunRecord.read(directory).summary()
        else:
            summary = read_data(directory / "summary.txt").decode("utf-8", errors="replace")
        print(terminal_text(f"{summary.rstrip()}\nRun record: {directory}"))
    return 0
