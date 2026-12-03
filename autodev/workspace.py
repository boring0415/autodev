"""File visibility, optimistic edits and the diff for one agent run."""

import difflib
import io
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath


MAX_TEXT = 128 * 1024
_EXCLUDED = {
    ".git", ".autodev", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", ".docker", ".kube", "id_rsa", "id_ed25519",
    ".venv", ".tools", "__pycache__", ".pytest_cache", "node_modules", "build",
}


def _excluded(name: str) -> bool:
    name = name.casefold()
    return (name in _EXCLUDED or name == ".env" or name.startswith(".env.")
            or name.endswith((".pem", ".key", ".p12", ".pfx")))


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=root, capture_output=True, timeout=15,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git did not respond within 15 seconds.") from exc


def _checked_git(result: subprocess.CompletedProcess) -> bytes:
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "git failed")
    return result.stdout


def _text(path: Path) -> str:
    with path.open("rb") as stream:
        data = stream.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT or b"\0" in data:
        raise ValueError("expected a UTF-8 text file up to 128 KiB")
    return data.decode("utf-8")


@dataclass
class ToolContext:
    repository_root: Path
    _seen: dict[str, str] = field(default_factory=dict, init=False)
    _original: dict[str, str | None] = field(default_factory=dict, init=False)
    _tracked: set[str] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.repository_root = self.repository_root.resolve(strict=True)
        if (self.repository_root / ".git").exists():
            raw = _checked_git(_git(self.repository_root, "ls-files", "--cached", "-z"))
            self._tracked = {os.fsdecode(name) for name in raw.split(b"\0") if name}

    def safe_path(self, relative_path: str) -> Path:
        if not isinstance(relative_path, str) or not relative_path:
            raise ValueError("path must be a relative file name")
        portable = PureWindowsPath(relative_path)
        parts = Path(relative_path).parts
        if (not parts or portable.anchor or ".." in portable.parts or ":" in relative_path
                or any(_excluded(p) or PureWindowsPath(p).is_reserved() or p.endswith((" ", "."))
                       for p in portable.parts)
                or any(ord(c) < 32 for c in relative_path)):
            raise ValueError(f"restricted path: {relative_path!r}")
        path = self.repository_root
        for part in parts:
            path = path / part
            if path.is_symlink() or path.is_junction():
                raise ValueError("symbolic links and junctions are excluded")
            if path.is_dir() and (path / ".git").exists():
                raise ValueError("nested repositories are excluded")
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise ValueError("expected a regular file without hard links")
        return path

    def files(self) -> list[str]:
        root = self.repository_root
        if self._tracked is not None:
            names = self._tracked.union(self._original)
        else:
            names = []
            for directory, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if not _excluded(d)
                           and not (Path(directory) / d).is_junction()
                           and not (Path(directory) / d / ".git").exists()]
                names.extend((Path(directory) / f).relative_to(root).as_posix() for f in files)
        visible = []
        for name in names:
            try:
                if self.safe_path(name).is_file():
                    visible.append(name)
            except ValueError:
                continue
        return sorted(visible)

    def _target(self, path: str) -> tuple[Path, str]:
        target = self.safe_path(path)
        name = target.relative_to(self.repository_root).as_posix()
        if self._tracked is not None:
            if target.exists() and name not in self._tracked and name not in self._original:
                raise ValueError(f"{name} is outside this run's tracked files")
            ignored = _git(self.repository_root, "check-ignore", "--quiet", "--", name)
            if ignored.returncode == 0:
                raise ValueError(f"Git ignores {name}")
            if ignored.returncode != 1:
                _checked_git(ignored)
        return target, name

    def read(self, path: str) -> str:
        target, name = self._target(path)
        contents = _text(target)
        if name in self._seen and self._seen[name] != contents:
            raise ValueError(f"concurrent change to {name}; start a new run after review")
        self._seen[name] = contents
        return contents

    def check_edits(self) -> None:
        for name in self._original:
            target, _ = self._target(name)
            if not target.exists() or _text(target) != self._seen[name]:
                raise ValueError(f"concurrent change to {name}; start a new run after review")

    def edit(self, path: str, content: str) -> str:
        if not isinstance(content, str) or "\0" in content or len(content.encode("utf-8")) > MAX_TEXT:
            raise ValueError("content must be UTF-8 text up to 128 KiB")
        target, name = self._target(path)
        old = self._seen.get(name)
        if old is None and target.exists():
            raise ValueError(f"read_file {name} before editing it")
        if name not in self._original and self._tracked is not None:
            status = _git(self.repository_root, "--literal-pathspecs", "status", "--porcelain",
                          "--untracked-files=all", "--", name)
            if _checked_git(status):
                raise ValueError(f"{name} has changes outside this run; review them first")
        if old is not None and "\r\n" in old and "\n" not in old.replace("\r\n", ""):
            content = content.replace("\r\n", "\n").replace("\n", "\r\n")
        target.parent.mkdir(parents=True, exist_ok=True)
        stream = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                stream.write(content.encode("utf-8"))
            self.safe_path(name)
            if old is None:
                # link publishes a complete file and fails if another writer created it.
                os.link(temporary, target)
            else:
                if not target.exists() or _text(target) != old:
                    raise ValueError(f"concurrent change to {name}; start a new run after review")
                if content == old:
                    raise ValueError(f"{name} already has that content")
                temporary.chmod(stat.S_IMODE(target.stat().st_mode))
                os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        self._original.setdefault(name, old)
        self._seen[name] = content
        return name

    def changed_files(self) -> list[str]:
        return [name for name, old in self._original.items() if self._seen[name] != old]

    def diff(self) -> str:
        """Patch published by this run. Outside writers never become part of the patch."""
        chunks = []
        for name in self.changed_files():
            old = self._original[name]
            new = self._seen[name]
            chunks.append(f"diff --git a/{name} b/{name}\n")
            if old is None:
                chunks.append("new file mode 100644\n")
            lines = difflib.unified_diff(io.StringIO(old or "").readlines(),
                                         io.StringIO(new).readlines(),
                                         f"a/{name}" if old is not None else "/dev/null", f"b/{name}")
            for line in lines:
                chunks.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        return "".join(chunks)
