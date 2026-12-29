import json
import sys
import time
from pathlib import Path
from typing import Any

from .privacy import redact


def print_json(value: object) -> None:
    """Keep machine results valid even on terminals without Unicode support."""
    encoding = getattr(sys.stdout, "encoding", "") or ""
    print(json.dumps(value, ensure_ascii=encoding.lower() not in {"utf8", "utf-8"}, allow_nan=False))


def terminal_text(value: str) -> str:
    """Source files and compiler output can contain terminal control sequences."""
    return "".join(c for c in redact(value) if c.isprintable() or c in "\n\t")


def display_text(message: str, limit: int = 500) -> str:
    message = redact(message)
    return " ".join("".join(c if c.isprintable() else " " for c in message).split())[:limit]


class JsonlLogger:
    def __init__(self, path: Path, run_id: str):
        self.path = path
        self.run_id = run_id

    def event(self, *, phase: str, event: str, iteration: int, **metadata: Any) -> None:
        """Record action summaries. Full prompts, file bodies and command streams stay out of JSONL."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"run_id": self.run_id, "timestamp": time.time(), "phase": phase,
                  "event": event, "iteration": iteration, **metadata}
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
