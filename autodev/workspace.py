"""File visibility, optimistic edits and the diff for one agent run."""

import difflib
import hashlib
import io
import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

from .privacy import check_public
from .repository import changes, git, head, output
from .state import FileChange
from .storage import open_regular
from .verification import protect_tests

if sys.version_info >= (3, 13):
    from ntpath import isreserved as _reserved
else:
    def _reserved(name: str) -> bool:
        return PureWindowsPath(name).is_reserved()


MAX_TEXT = 128 * 1024
MAX_VIEW = 12_000
DEPENDENCY_DIRS = {"vendor", "third_party", "deps", "_deps"}
_EXCLUDED = {
    ".git", ".autodev", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", ".docker", ".kube", ".envrc", ".curlrc", ".bash_history",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519", "id_ed25519_sk",
    ".venv", ".tools", "__pycache__", ".pytest_cache", "node_modules", "build",
}


def _excluded(name: str) -> bool:
    name = name.casefold()
    return (name in _EXCLUDED or name == ".env" or name.startswith(".env.")
            or name.endswith((".pem", ".key", ".p12", ".pfx")))


def _search_order(name: str) -> tuple[bool, bool, str]:
    """Spend the bounded search on project code before dependencies and generated reference docs."""
    lower = name.casefold()
    dependency = not DEPENDENCY_DIRS.isdisjoint(lower.split("/")[:-1])
    document = lower.endswith((".md", ".rst", ".html", ".csv", ".log"))
    return dependency, document, name


def _text(path: Path) -> str:
    with open_regular(path, source=True) as stream:
        data = stream.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT or b"\0" in data:
        raise ValueError("expected a UTF-8 text file up to 128 KiB")
    text = data.decode("utf-8")
    check_public(text, "this source file")
    return text


def _line_endings(content: str, original: str | None) -> str:
    if not original or "\n" not in original:
        return content
    if "\r\n" not in original:
        return content.replace("\r\n", "\n")
    if "\n" not in original.replace("\r\n", ""):
        return content.replace("\r\n", "\n").replace("\n", "\r\n")
    return content


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _original_text(repo: Path, commit: str, name: str, expected: str) -> str:
    # Read the Git blob directly, without executing smudge filters or text conversion tools.
    ref = f"{commit}:{name}"
    if int(output(git(repo, "cat-file", "-s", ref))) <= MAX_TEXT:
        raw = output(git(repo, "cat-file", "blob", ref)).decode("utf-8")
        for candidate in (raw, raw.replace("\n", "\r\n")):
            if _digest(candidate) == expected:
                return candidate
    raise ValueError(f"Cannot reproduce the original bytes of {name} from Git; review the patch manually.")


@dataclass
class ToolContext:
    repository_root: Path
    base_commit: str = field(default="", init=False)
    _root_info: os.stat_result = field(init=False, repr=False)
    _seen: dict[str, str] = field(default_factory=dict, init=False)
    _partial: dict[str, tuple[int, int]] = field(default_factory=dict, init=False)
    _original: dict[str, str | None] = field(default_factory=dict, init=False)
    _modes: dict[str, int] = field(default_factory=dict, init=False)
    _tracked: set[str] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.repository_root = self.repository_root.resolve(strict=True)
        self._root_info = self.repository_root.stat()
        if (self.repository_root / ".git").exists():
            self.base_commit = head(self.repository_root)
            raw = output(git(self.repository_root, "ls-files", "--cached", "-z"))
            self._tracked = {os.fsdecode(name) for name in raw.split(b"\0") if name}

    @staticmethod
    def _parts(relative_path: str) -> tuple[str, ...]:
        if not isinstance(relative_path, str) or not relative_path:
            raise ValueError("path must be a relative file name")
        check_public(relative_path, "file paths")
        portable = PureWindowsPath(relative_path)
        parts = Path(relative_path).parts
        if (not parts or portable.anchor or ".." in portable.parts
                or any(c in relative_path for c in ':*?"<>|')
                or any(_excluded(p) or _reserved(p) or p.endswith((" ", "."))
                       for p in portable.parts)
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in relative_path)):
            raise ValueError(f"restricted path: {relative_path!r}")
        return parts

    def _check_root(self) -> None:
        if not os.path.samestat(self._root_info, self.repository_root.lstat()):
            raise ValueError("The working tree root changed during this run. Review the original checkout.")

    def safe_path(self, relative_path: str, *, must_exist: bool = False) -> Path:
        self._check_root()
        path = self.repository_root
        info = None
        for part in self._parts(relative_path):
            path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                if must_exist:
                    raise ValueError("missing file") from None
                info = None
                continue  # edit_file can create a new folder or file.
            if stat.S_ISLNK(info.st_mode) or path.is_junction():
                raise ValueError("symbolic links and junctions are excluded")
            if stat.S_ISDIR(info.st_mode) and os.path.lexists(path / ".git"):
                raise ValueError("nested repositories are excluded")
        if info and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError("expected a regular file without hard links")
        return path

    def _names(self) -> Iterator[str]:
        if self._tracked is not None:
            yield from self._tracked.union(self._original)
            return
        root = self.repository_root
        for directory, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not _excluded(d)
                       and not (Path(directory) / d).is_junction()
                       and not os.path.lexists(Path(directory) / d / ".git")]
            yield from ((Path(directory) / f).relative_to(root).as_posix() for f in files)

    def visible_files(self, path: str | None = None, pattern: str | None = None,
                      *, search: bool = False) -> Iterator[tuple[str, Path]]:
        """Recheck each path immediately before use, stopping when a search has enough matches."""
        if pattern is not None and (not isinstance(pattern, str) or not 1 <= len(pattern) <= 256
                                    or any(c in pattern for c in ("/", "\\", "\0"))):
            raise ValueError("pattern must be a filename glob like '*.cpp'. Use path for the directory.")
        if isinstance(path, str) and ("*" in path or "?" in path):
            raise ValueError("Use pattern for filename wildcards and path for a specific directory.")
        scope = Path(*self._parts(path)).as_posix() if path is not None and path not in (".", "./") else ""
        for name in sorted(self._names(), key=_search_order if search else None):
            if scope and name != scope and not name.startswith(scope + "/"):
                continue
            if pattern and not fnmatchcase(name.rpartition("/")[2], pattern):
                continue
            try:
                source = self.safe_path(name, must_exist=True)
            except ValueError:
                continue
            yield name, source

    def files(self, path: str | None = None, pattern: str | None = None) -> list[str]:
        return [name for name, _ in self.visible_files(path, pattern)]

    def search_sources(self, path: str | None, pattern: str | None) -> Iterator[tuple[str, str]]:
        """Share the text and credential limits of read_file without granting write access."""
        for name, source in self.visible_files(path, pattern, search=True):
            try:
                yield name, _text(source)
            except (OSError, ValueError):
                continue

    def _target(self, path: str) -> tuple[Path, str]:
        target = self.safe_path(path)
        name = target.relative_to(self.repository_root).as_posix()
        if self._tracked is not None:
            if target.exists() and name not in self._tracked and name not in self._original:
                raise ValueError(f"{name} is outside this run's tracked files")
            ignored = git(self.repository_root, "check-ignore", "--quiet", "--", name)
            if ignored.returncode == 0:
                raise ValueError(f"Git ignores {name}")
            if ignored.returncode != 1:
                output(ignored)
        return target, name

    def _current(self, path: str) -> tuple[str, str]:
        target, name = self._target(path)
        if not target.exists():
            raise ValueError(f"{name} does not exist. Use list_files to locate the source.")
        contents = _text(target)
        if name in self._seen and self._seen[name] != contents:
            raise ValueError(f"concurrent change to {name}; start a new run after review")
        return name, contents

    def read(self, path: str) -> str:
        name, contents = self._current(path)
        self._seen[name] = contents
        self._partial.pop(name, None)
        return contents

    def read_window(self, path: str, start_line: int = 1, end_line: int | None = None) -> str | dict:
        """Return complete lines and authorize replacements only within the displayed text."""
        if (type(start_line) is not int or start_line < 1 or
                end_line is not None and (type(end_line) is not int or end_line < start_line)):
            raise ValueError("use positive, inclusive line numbers with start_line <= end_line")
        name, contents = self._current(path)
        lines = io.StringIO(contents).readlines()
        if start_line > max(1, len(lines)):
            raise ValueError(f"{name} has only {len(lines)} lines")
        begin = sum(map(len, lines[:start_line - 1]))
        stop = begin
        last = start_line - 1
        for line in lines[last:end_line]:
            if stop - begin + len(line) > MAX_VIEW:
                break
            stop += len(line)
            last += 1
        if stop == begin and contents:
            raise ValueError(f"line {start_line} exceeds the {MAX_VIEW}-character preview limit")
        self._seen[name] = contents
        if begin == 0 and stop == len(contents):
            self._partial.pop(name, None)
            return contents
        self._partial[name] = (begin, stop)
        return {"start_line": start_line, "end_line": last, "total_lines": len(lines),
                "content": contents[begin:stop]}

    def check_edits(self) -> None:
        self._check_root()
        for name in self._original:
            target, _ = self._target(name)
            if (not target.exists() or _text(target) != self._seen[name]
                    or stat.S_IMODE(target.stat().st_mode) != self._modes[name]):
                raise ValueError(f"concurrent change to {name}; start a new run after review")
        if self._tracked is not None:
            if head(self.repository_root) != self.base_commit:
                raise ValueError("Git HEAD changed during the run. Review the working tree.")
            for name, status in changes(self.repository_root).items():
                # Untracked files never enter snapshots unless this run created them.
                if status != "??" and (name not in self._original or status != " M"):
                    raise ValueError(f"concurrent change to {name}; review the working tree")

    def checkpoint(self) -> dict[str, FileChange]:
        return {name: FileChange(before=_digest(old) if old is not None else None,
                                 after=_digest(self._seen[name]), mode=self._modes[name])
                for name, old in self._original.items() if self._seen[name] != old}

    def restore(self, commit: str, files: dict[str, FileChange]) -> None:
        """Adopt only byte-identical edits. Never apply a patch or restore files on disk."""
        if self._tracked is None or commit != self.base_commit or self._seen:
            raise ValueError("Resume requires a fresh context at the recorded Git HEAD.")
        expected = {name: "??" if change.before is None else " M" for name, change in files.items()}
        if changes(self.repository_root) != expected:
            raise ValueError("Working tree or index differs from the saved run. Review changes before resuming.")
        originals: dict[str, str | None] = {}
        current = {}
        for name, change in files.items():
            target = self.safe_path(name)
            if (target.relative_to(self.repository_root).as_posix() != name
                    or (name in self._tracked) != (change.before is not None)):
                raise ValueError(f"Unexpected checkpoint path: {name}")
            text = _text(target)
            if _digest(text) != change.after or stat.S_IMODE(target.stat().st_mode) != change.mode:
                raise ValueError(f"File changed since the saved run: {name}. Your changes were preserved.")
            original = (None if change.before is None
                        else _original_text(self.repository_root, commit, name, change.before))
            protect_tests(name, original, text)
            originals[name] = original
            current[name] = text
        self._original = originals
        self._seen = current
        self._modes = {name: change.mode for name, change in files.items()}
        self._partial = dict.fromkeys(files, (0, 0))  # The new model session must read before editing.
        self.check_edits()

    def edit(self, path: str, content: str) -> str:
        target, name = self._target(path)
        if name in self._partial:
            raise ValueError(f"only part of {name} was read; use replace_text within that range")
        return self._publish(target, name, content)

    def replace(self, path: str, old: str, new: str) -> str:
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError("old must be non-empty text and new must be text")
        target, name = self._target(path)
        if name not in self._seen:
            raise ValueError(f"read_file {name} before replacing text")
        contents = self._seen[name]
        old, new = _line_endings(old, contents), _line_endings(new, contents)
        offset = contents.find(old)
        if offset < 0:
            raise ValueError("old text not found; read the current lines and include exact whitespace")
        if contents.find(old, offset + 1) >= 0:
            raise ValueError("old text must be unique; include more surrounding lines")
        begin, stop = self._partial.get(name, (0, len(contents)))
        if offset < begin or offset + len(old) > stop:
            raise ValueError("read_file the lines to be changed before replacing text")
        self._publish(target, name, contents[:offset] + new + contents[offset + len(old):])
        if name in self._partial:
            self._partial[name] = (begin, stop + len(new) - len(old))
        return name

    def _publish(self, target: Path, name: str, content: str) -> str:
        old = self._seen.get(name)
        if isinstance(content, str):
            content = _line_endings(content, old)
        if not isinstance(content, str) or "\0" in content or len(content.encode("utf-8")) > MAX_TEXT:
            raise ValueError("content must be UTF-8 text up to 128 KiB")
        check_public(content, "the proposed file contents")
        if old is None and target.exists():
            raise ValueError(f"read_file {name} before editing it")
        protect_tests(name, self._original.get(name, old), content)
        if self._tracked is not None:
            self.check_edits()
        self.safe_path(name)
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
        self._modes[name] = stat.S_IMODE(target.stat().st_mode)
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
            before, after = io.StringIO(old or "").readlines(), io.StringIO(new).readlines()
            # difflib ignores frequent lines in large files. Give an identical final line
            # a unique anchor so an unchanged repetitive suffix stays out of the patch.
            # Source text cannot contain NUL, and the marker never leaves this loop.
            if before and after and before[-1] == after[-1]:
                before[-1] = after[-1] = before[-1] + "\0"
            lines = difflib.unified_diff(before, after,
                                         f"a/{name}" if old is not None else "/dev/null", f"b/{name}")
            for line in lines:
                line = line.removesuffix("\0")
                chunks.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        return "".join(chunks)
