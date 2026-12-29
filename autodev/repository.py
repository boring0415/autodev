"""Read the actual Git worktree and index without taking optional locks."""

import os
import subprocess
from pathlib import Path

from .privacy import child_env

_GIT_PATHS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}


def git(repo: Path, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=repo, capture_output=True, timeout=timeout, check=False,
            env={key: value for key, value in child_env().items() if key not in _GIT_PATHS},
        )
    except FileNotFoundError as exc:
        raise ValueError("Install Git and ensure git is on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Git did not respond within {timeout} seconds.") from exc


def output(result: subprocess.CompletedProcess[bytes]) -> bytes:
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "git failed")
    return result.stdout


def repository_root(path: Path, *, discover: bool = False) -> Path:
    repo = path.expanduser().resolve()
    if not repo.is_dir():
        raise ValueError(f"Repository directory does not exist: {repo}")
    result = git(repo, "rev-parse", "--show-toplevel")
    if result.returncode and b"not a git repository" in result.stderr.lower():
        raise ValueError("Run inside a Git project or pass --repo PATH. Try 'autodev demo --build' for a sample.")
    # Git adds one newline. On POSIX a second newline can be part of a different checkout's name.
    raw = output(result).removesuffix(b"\n")
    name = os.fsdecode(raw.removesuffix(b"\r") if os.name == "nt" else raw)
    if not Path(name).is_absolute() or any(
        ord(c) < 32 or 127 <= ord(c) < 160 or 0xD800 <= ord(c) <= 0xDFFF for c in name
    ):
        raise ValueError("Invalid Git working tree path. Use a UTF-8 path without control characters.")
    root = Path(name).resolve(strict=True)
    if not repo.is_relative_to(root):
        raise ValueError("Git points outside this directory tree. Check core.worktree or pass the working tree root.")
    if root != repo and not discover:
        raise ValueError(f"Choose the Git working tree root: {root}")
    return root


def head(repo: Path) -> str:
    result = git(repo, "rev-parse", "--verify", "--quiet", "HEAD")
    return "" if result.returncode == 1 else output(result).strip().decode("ascii")


def changes(repo: Path) -> dict[str, str]:
    flags = output(git(repo, "ls-files", "-v", "-z"))
    if any(row and (row[:1].islower() or row.startswith(b"S")) for row in flags.split(b"\0")):
        raise ValueError("Use a full checkout without hidden index changes "
                         "(assume-unchanged or skip-worktree).")
    status = output(git(repo, "status", "--porcelain=v1", "-z", "--no-renames",
                        "--untracked-files=all", "--ignore-submodules=none"))
    return {os.fsdecode(row[3:]): row[:2].decode("ascii") for row in status.split(b"\0") if row}


def clean_repository(path: Path) -> Path:
    repo = repository_root(path)
    dirty = changes(repo)
    if dirty:
        lines = "\n".join(f"{status} {name}" for name, status in dirty.items())
        raise ValueError("Working tree has existing changes. Use a clean checkout or run with --worktree "
                         "to edit an isolated copy of HEAD.\n" + lines[:2000])
    return repo


def add_worktree(source: Path, target: Path) -> None:
    """Use an immutable commit, never the user's staged, unstaged or untracked files."""
    commit = head(source)
    if not commit:
        raise ValueError("--worktree needs an existing Git commit.")
    if target.exists() or target.is_symlink():
        raise ValueError("The isolated worktree path is already in use.")
    output(git(source, "-c", f"core.hooksPath={os.devnull}", "-c", "submodule.recurse=false",
               "worktree", "add", "--quiet", "--detach", str(target), commit, timeout=120))


def remove_unused_worktree(source: Path, target: Path) -> None:
    """Only called on preflight failure, before a run begins. Never force removal."""
    output(git(source, "-c", f"core.hooksPath={os.devnull}", "worktree", "remove", str(target)))
