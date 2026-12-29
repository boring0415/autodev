"""Compact model observations without losing file ranges or command status."""

import json
import re
from itertools import zip_longest
from pathlib import Path
from typing import Any

from .privacy import redact
from .state import CommandResult, Phase

_DIAGNOSTIC = re.compile(
    r"error[: ]|undefined reference|failed|expected|assertion|exception|no tests were found",
    re.IGNORECASE,
)
_PRIMARY = re.compile(
    r"\berror:|cmake error\b|undefined reference|\b\w+Error:|no tests were found"
    r"|multiple definition of|duplicate symbol|cannot find -l|note: candidates? (?:is|are)\b"
    r"|expected.{0,160}\b(?:got|actual)\b|assertion.{0,160}\bfailed\b", re.I,
)


def primary_diagnostics(output: str) -> list[str]:
    # Most streamed chunks are build progress. Avoid a regex match per line there.
    lower = output.lower()
    if not any(word in lower for word in ("error:", "cmake error", "undefined reference", "multiple definition",
                                         "duplicate symbol", "cannot find -l", "note: candidate",
                                         "no tests", "got", "actual", "assertion")):
        return []
    found = []
    details = 0
    for line in output.splitlines():
        if _PRIMARY.search(line):
            found.append(line.strip())
            # CMake prints the failing command first, then an indented reason and sometimes a path.
            details = 2 if line.lstrip().lower().startswith("cmake error") else 0
        elif details and line.strip():
            if line[0].isspace():
                found.append(line.rstrip())
                details -= 1
            else:
                details = 0
    return found


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit // 2] + "\n[observation shortened]\n" + text[-limit // 2:]


def recorded_arguments(arguments: dict) -> dict:
    """Keep locations and diagnostic commands, never duplicate edit bodies."""
    recorded = {}
    for key in ("path", "pattern", "query", "start_line", "end_line", "command", "timeout"):
        if key in arguments:
            value = arguments[key]
            text = str(value)
            recorded[key] = shorten(text, 1000) if len(text) > 1000 else value
    return recorded


def tool_label(name: str, arguments: dict) -> str:
    """Show intent and location without copying queries, code or command arguments to the log."""
    label = {
        "list_files": "Inspect files", "search_code": "Search code", "read_file": "Read",
        "edit_file": "Write", "replace_text": "Replace text in", "git_diff": "Review changes",
        "run_command": "Run diagnostic in Docker",
    }.get(name, name)
    path = arguments.get("path")
    if isinstance(path, str):
        label += " " + path[:200]
    if name == "read_file" and ("start_line" in arguments or "end_line" in arguments):
        start, end = arguments.get("start_line", 1), arguments.get("end_line")
        if type(start) is int and (end is None or type(end) is int):
            label += f" lines {start}..{end or ''}"
    return label


def diagnosis(result: CommandResult) -> str:
    """Favor the first actionable diagnostic over build-system cleanup messages."""
    output = redact(result.stderr + "\n" + result.stdout)
    lines = primary_diagnostics(output)
    if not lines:
        lines = [line.strip() for line in output.splitlines() if _DIAGNOSTIC.search(line)]
    return ("\n".join(lines[:5]) or output.strip()[-800:])[:800]


def command_view(result: CommandResult) -> dict:
    stdout = shorten(redact(result.stdout), 4000)
    stderr = shorten(redact(result.stderr), 4000)
    view = {"exit_code": result.exit_code, "timed_out": result.timed_out, "stdout": stdout, "stderr": stderr}
    if result.exit_code and (len(result.stdout) > 4000 or len(result.stderr) > 4000):
        reason = diagnosis(result)
        if reason and reason not in stdout and reason not in stderr:
            view["diagnostic"] = reason
    return view


def _preview(rows: list, budget: int = 5500) -> list:
    for index, row in enumerate(rows):
        budget -= len(json.dumps(row, ensure_ascii=False)) + 2
        if budget < 0:
            return rows[:index]
    return rows


def _file_overview(names: list[str], task: str, scope: str | None) -> tuple[list, list]:
    """A long first directory should not displace the task's sources or other subtrees."""
    prefix = Path(scope).as_posix() + "/" if scope else ""
    folders: dict[str, list[str]] = {}
    roots, manifests = [], []
    relevant: list[tuple[int, str]] = []
    task = task[:4096].casefold()
    for name in names:
        folder, sep, _ = name.removeprefix(prefix).partition("/")
        if sep:
            folders.setdefault(folder, []).append(name)
        else:
            roots.append(name)
        filename = name.rpartition("/")[2]
        if filename in {"README.md", "CMakeLists.txt", "Makefile", "pyproject.toml", "pytest.ini"}:
            manifests.append(name)
        stem = filename.rpartition(".")[0] or filename
        stem = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stem)
        words = re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", stem.casefold())
        if score := max((len(word) for word in words if word in task), default=0):
            relevant.append((-score, name))
    directories = _preview([{"path": (prefix + key).removeprefix("./"), "files": len(group)}
                            for key, group in folders.items()], 1100)
    samples = [group[i] for i in range(4) for group in folders.values() if i < len(group)]
    matches = [name for _, name in sorted(relevant)[:24]]
    ranked = list(dict.fromkeys(matches + manifests[:16] + roots[:24] + samples))
    return _preview(ranked, 4300), directories


def _preview_list(name: str, output: list, task: str, path: str | None, changed: set[str]) -> tuple[list, dict]:
    metadata = {}
    if name == "search_code":
        if len(output) == 100:
            metadata["match_limit"] = 100
        if changed:
            current = [hit for hit in output if hit["path"] not in changed]
            if len(current) < len(output):
                metadata["note"] = "Matches from edited files omitted. Search again for current text."
            output = current
    rows = _preview(output)
    if len(rows) < len(output):
        metadata.update(truncated=True, total=len(output))
        if name == "list_files":
            rows, metadata["directories"] = _file_overview(output, task, path)
        elif name == "search_code":
            # Show each file's first hit before a dense header can fill the entire observation.
            groups: dict[str, list] = {}
            for hit in output:
                groups.setdefault(hit["path"], []).append(hit)
            rows = _preview([hit for group in zip_longest(*groups.values()) for hit in group if hit])
    return rows, metadata


def recent_observations(history: list[dict[str, Any]], task: str = "") -> list[dict]:
    recent = []
    changed = set()
    shown_read = False
    for call in reversed(history[-6:]):
        name, args, result = call["tool"], call["arguments"], call["result"]
        output = result["output"]
        entry = {"ok": result["ok"], "error": redact(result["error"] or "")[:1000]}
        path = args.get("path")
        if name == "read_file" and result["ok"] and isinstance(path, str):
            if Path(path).as_posix() in changed:
                output = "[edited since this read; use read_file for current text]"
            elif shown_read and len(str(output)) > 3000:
                output = "[earlier read omitted; request the relevant line range if needed]"
            else:
                shown_read = True
        elif name == "git_diff" and changed and result["ok"]:
            output = "[edited since this diff, use git_diff for current changes]"
        elif name == "run_command" and isinstance(output, dict):
            # The full current verification has its own field in the request.
            if call["phase"] in (Phase.VERIFY, Phase.ANALYZE):
                output = {"exit_code": output.get("exit_code"), "timed_out": output.get("timed_out", False)}
                entry["error"] = ""
            else:
                output = {key: shorten(redact(value), 2500) if isinstance(value, str) else value
                          for key, value in output.items() if key != "test_cases"}
        elif isinstance(output, list):
            output, metadata = _preview_list(name, output, task, path, changed)
            entry.update(metadata)
        elif isinstance(output, str):
            output = shorten(output, 6000)
        entry["output"] = output
        recent.append({"tool": name, "arguments": args, "result": entry})
        changed.update(result.get("modified_files", []))
    return recent[::-1]
