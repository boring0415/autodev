"""User-local data, atomic file publication and one writer per checkout."""

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO


def home() -> Path:
    # Git reports physical roots even when the user's home itself has an alias.
    root = Path.home().resolve() / ".autodev"
    if root.is_symlink() or root.is_junction():
        raise ValueError("AutoDev's data directory must not be a link.")
    return root


def private_directory(path: Path) -> Path:
    root = home()
    root.mkdir(mode=0o700, exist_ok=True)
    current = root
    for name in path.relative_to(root).parts:
        if name == "..":
            raise ValueError("Invalid storage path.")
        current /= name
        if current.is_symlink() or current.is_junction():
            raise ValueError(f"Refusing a linked data directory: {current}")
        current.mkdir(mode=0o700, exist_ok=True)
    return current


def atomic_write(path: Path, data: str | bytes, *, replace: bool = True) -> None:
    """Publish complete private files. Exported patches must never clobber another writer."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data.encode("utf-8") if isinstance(data, str) else data)
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def open_regular(path: Path, *, source: bool = False) -> Iterator[IO[bytes]]:
    """Check the opened file too. A path may have changed since the visibility check."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError(f"Missing or unsafe file: {path.name}")
    # Source paths are already physical. Recheck their parent after selection and
    # bind the opened file to the identity observed immediately before this check.
    if source and path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f"Source directory changed before opening: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise ValueError(f"File changed before opening: {path.name}")
        yield stream
        after = os.fstat(stream.fileno())
        # A reader of run.json can keep an old complete checkpoint during atomic
        # publication. For project sources, even a rename over the path invalidates it.
        if (after.st_mtime_ns != opened.st_mtime_ns or after.st_size != opened.st_size
                or source and (after.st_nlink != 1 or after.st_ctime_ns != opened.st_ctime_ns
                               or not os.path.samestat(after, path.lstat()))):
            raise ValueError(f"File changed during read: {path.name}")


def read_data(path: Path) -> bytes:
    with open_regular(path) as stream:
        return stream.read()


def project_key(repo: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(repo.resolve()))).hexdigest()[:24]


def _try_lock(stream: IO[bytes]) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


def run_active(repo: Path, run_id: str) -> bool:
    path = home() / "locks" / project_key(repo)
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        stream.seek(1)  # Windows locks the first byte, not the ID following it.
        return stream.read(33) == run_id.encode("ascii") and not _try_lock(stream)


@contextmanager
def workspace_lock(repo: Path, run_id: str = "") -> Iterator[None]:
    """Advisory locks are released by the OS even after a killed process."""
    if home().resolve().is_relative_to(repo):
        raise ValueError("The repository contains AutoDev's data directory. Use a separate checkout.")
    path = private_directory(home() / "locks") / project_key(repo)
    if path.is_symlink():
        raise ValueError("Refusing a linked run lock.")
    with path.open("a+b") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise ValueError("Refusing a linked run lock.")
        if not _try_lock(stream):
            raise ValueError("Another AutoDev run is active in this working tree.")
        stream.truncate(0)
        stream.write(b" " + run_id.encode("ascii"))
        stream.flush()
        yield
