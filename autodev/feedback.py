"""Compact model observations without losing file ranges or command status."""

import json
import re
from pathlib import Path
from typing import Any

from .state import CommandResult, Phase

_DIAGNOSTIC = re.compile(
    r"error[: ]|undefined reference|failed|expected|assertion|exception|no tests were found",
    re.IGNORECASE,
)


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit // 2] + "\n[observation shortened]\n" + text[-limit // 2:]


def recorded_arguments(arguments: dict) -> dict:
    """Keep locations and diagnostic commands, never duplicate edit bodies."""
    recorded = {}
    for key in ("path", "query", "start_line", "end_line", "command", "timeout"):
        if key in arguments:
            value = arguments[key]
            text = str(value)
            recorded[key] = shorten(text, 1000) if len(text) > 1000 else value
    return recorded


def diagnosis(result: CommandResult) -> str:
    """Favor the first actionable diagnostic over build-system cleanup messages."""
    output = result.stderr + "\n" + result.stdout
    lines = [line.strip() for line in output.splitlines() if _DIAGNOSTIC.search(line)]
    return ("\n".join(lines[:5]) or output.strip()[-800:])[:800]


def command_view(result: CommandResult) -> dict:
    return {"exit_code": result.exit_code, "timed_out": result.timed_out,
            "stdout": shorten(result.stdout, 4000), "stderr": shorten(result.stderr, 4000)}


def _preview(rows: list) -> list:
    budget = 5500
    for index, row in enumerate(rows):
        budget -= len(json.dumps(row, ensure_ascii=False)) + 2
        if budget < 0:
            return rows[:index]
    return rows


def recent_observations(history: list[dict[str, Any]]) -> list[dict]:
    recent = []
    changed = set()
    shown_read = False
    for call in reversed(history[-6:]):
        name, args, result = call["tool"], call["arguments"], call["result"]
        output = result["output"]
        entry = {"ok": result["ok"], "error": (result["error"] or "")[:1000]}
        path = args.get("path")
        if name == "read_file" and result["ok"] and isinstance(path, str):
            if Path(path).as_posix() in changed:
                output = "[edited since this read; use read_file for current text]"
            elif shown_read and len(str(output)) > 3000:
                output = "[earlier read omitted; request the relevant line range if needed]"
            else:
                shown_read = True
        elif name == "run_command" and isinstance(output, dict):
            # The full current verification has its own field in the request.
            if call["phase"] in (Phase.VERIFY, Phase.ANALYZE):
                output = {"exit_code": output.get("exit_code"), "timed_out": output.get("timed_out", False)}
                entry["error"] = ""
            else:
                output = {key: shorten(value, 2500) if isinstance(value, str) else value
                          for key, value in output.items() if key != "ctest_cases"}
        elif isinstance(output, list):
            rows = _preview(output)
            if len(rows) < len(output):
                entry.update(truncated=True, total=len(output))
            output = rows
        elif isinstance(output, str):
            output = shorten(output, 6000)
        entry["output"] = output
        recent.append({"tool": name, "arguments": args, "result": entry})
        changed.update(result.get("modified_files", []))
    return recent[::-1]
