from collections.abc import Callable
from dataclasses import dataclass
from subprocess import TimeoutExpired

from ..sandbox.docker_runner import DockerRunner
from ..workspace import MAX_TEXT, ToolContext
from .base import Tool, ToolResult


def list_files(ctx: ToolContext, *, path: str | None = None, pattern: str | None = None) -> ToolResult:
    return ToolResult(True, ctx.files(path, pattern))


def read_file(ctx: ToolContext, *, path: str, start_line: int = 1, end_line: int | None = None) -> ToolResult:
    return ToolResult(True, ctx.read_window(path, start_line, end_line))


def search_code(ctx: ToolContext, *, query: str, path: str | None = None,
                pattern: str | None = None) -> ToolResult:
    if not isinstance(query, str) or not query:
        raise ValueError("query must be non-empty text")
    matches = []
    for name in ctx.files(path, pattern):
        try:
            with ctx.safe_path(name).open("rb") as stream:
                data = stream.read(MAX_TEXT + 1)
            if len(data) > MAX_TEXT or b"\0" in data:
                continue
            for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
                if (column := line.find(query)) >= 0:
                    text = line.rstrip("\r")
                    start = max(0, min(column - 120, len(text) - 512))
                    match = {"path": name, "line": number, "text": text[start:start + 512]}
                    if len(text) > 512:
                        match.update(column=column + 1, truncated=True)
                    matches.append(match)
                    if len(matches) == 100:
                        return ToolResult(True, matches)
        except (OSError, ValueError):
            continue
    return ToolResult(True, matches)


def edit_file(ctx: ToolContext, *, path: str, content: str) -> ToolResult:
    name = ctx.edit(path, content)
    return ToolResult(True, name, modified_files=[name])


def replace_text(ctx: ToolContext, *, path: str, old: str, new: str) -> ToolResult:
    name = ctx.replace(path, old, new)
    return ToolResult(True, name, modified_files=[name])


def git_diff(ctx: ToolContext) -> ToolResult:
    return ToolResult(True, ctx.diff())


@dataclass
class RegisteredTool:
    name: str
    call: Callable[..., ToolResult]

    def run(self, context: ToolContext, **arguments) -> ToolResult:
        try:
            return self.call(context, **arguments)
        except (OSError, ValueError, TypeError, TimeoutExpired) as exc:
            return ToolResult(False, error=str(exc))


def default_tools(image: str = "autodev-cpp-sandbox:latest") -> dict[str, Tool]:
    runner = DockerRunner(image)

    def run_command(ctx: ToolContext, *, command: list[str], timeout: int = 30) -> ToolResult:
        ctx.check_edits()
        result = runner.run(command, repository_root=ctx, timeout=timeout)
        ctx.check_edits()
        ok = result.exit_code == 0 and not result.timed_out
        error = result.stderr or ("command timed out" if result.timed_out else f"exit {result.exit_code}")
        return ToolResult(ok, result.model_dump(), None if ok else error)

    return {fn.__name__: RegisteredTool(fn.__name__, fn)
            for fn in (list_files, read_file, search_code, edit_file, replace_text, run_command, git_diff)}
