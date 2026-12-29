"""Private, resumable run records. Each continuation keeps its parent's evidence intact."""

import hashlib
import json
import re
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, Field

from .agent import Agent
from .feedback import diagnosis
from .json_io import parse_object
from .logging import display_text
from .privacy import redact
from .providers.openai_compatible import Usage
from .state import AgentState, CommandResult, FileChange, Phase
from .storage import atomic_write, home, read_data, run_active
from .verification import Suite, redact_test_output, suite_problem, suite_summary
from .workspace import ToolContext


class RunRecord(BaseModel):
    state: AgentState
    base_commit: str
    image: str
    image_id: str
    verify_command: str
    suite: Suite | None
    model: str
    source_repository: str
    parent_id: str | None = None
    files: dict[str, FileChange] = Field(default_factory=dict)
    evidence: dict[str, str] = Field(default_factory=dict)
    usage: Usage = Field(default_factory=Usage)

    @property
    def directory(self) -> Path:
        return home() / "runs" / self.state.run_id

    @property
    def status(self) -> str:
        return "running" if self.state.final_status == "pending" else self.state.final_status

    @property
    def scripted(self) -> bool:
        return self.model == "scripted" and Path(self.state.repository_path) == self.directory / "repo"

    @property
    def verified(self) -> bool:
        state, test = self.state, self.state.test_result
        return (self.status == "verified" and state.current_phase == Phase.FINISH and state.verification_passed
                and bool(self.files) and state.verification_runs > 0 and not state.verification_issue
                and test is not None and test.succeeded)

    @property
    def elapsed(self) -> float | None:
        if self.status == "running" and self.state.started_at:
            return round(max(0, time.time() - self.state.started_at), 1)
        return self.state.duration_seconds

    def _save_evidence(self, name: str, text: str) -> None:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if self.evidence.get(name) != digest:
            atomic_write(self.directory / name, text)
            self.evidence[name] = digest

    def restore(self, context: ToolContext) -> None:
        """A removed worktree must never redirect a continuation into the user's checkout."""
        if context.repository_root != Path(self.state.repository_path):
            raise ValueError("The saved checkout now points elsewhere. Review its location before continuing.")
        context.restore(self.base_commit, self.files)

    def capture(self, agent: Agent, *, independent: CommandResult | None = None) -> None:
        """Write complete snapshots. An interrupted write must not corrupt a prior checkpoint."""
        files = agent.context.checkpoint()
        if files != self.files or "final.diff" not in self.evidence:
            self._save_evidence("final.diff", agent.context.diff())
            self.files = files
        if log := _verification_log(self.state, independent):
            self._save_evidence("verification.txt", redact(log))
        if self.status == "running":
            self._write_checkpoint()
            return
        # Reserve space for the human report first, but publish it only when its
        # checkpoint exists. A failed final save must never leave a success report.
        with TemporaryDirectory(dir=self.directory) as staging:
            summary = Path(staging) / "summary.txt"
            atomic_write(summary, self.summary() + "\n")
            self._write_checkpoint()
            summary.replace(self.directory / summary.name)

    def save_failed_checkpoint(self, agent: Agent) -> bool:
        """If an artifact could not be written, preserve the exact edit set for safe recovery."""
        self.files = agent.context.checkpoint()
        current = {"final.diff": agent.context.diff(), "verification.txt": redact(_verification_log(self.state))}
        for name, text in current.items():
            if hashlib.sha256(text.encode("utf-8")).hexdigest() != self.evidence.get(name):
                self.evidence.pop(name, None)
        try:
            self._write_checkpoint()
        except OSError:
            return False
        with suppress(OSError):
            atomic_write(self.directory / "summary.txt", self.summary() + "\n")
        return True

    def _write_checkpoint(self) -> None:
        data = self.model_dump(mode="json", exclude={"state": {"tool_history", "last_command_result"}})
        # Preserve file hashes and paths exactly. Prompts and full read results are never saved.
        state = data["state"]
        state["plan"] = [redact(item) for item in state["plan"]]
        state["task"] = redact(state["task"])
        state["verification_issue"] = redact(state["verification_issue"])
        for key in ("baseline_result", "first_suite_result", "test_result"):
            if command := state[key]:
                command["stdout"] = redact_test_output(self.suite, command["stdout"])
                command["stderr"] = redact(command["stderr"])
                if command.get("ctest_cases"):
                    command["ctest_cases"] = [(redact(name), status) for name, status in command["ctest_cases"]]
        # Publish the checkpoint after the evidence it describes.
        atomic_write(self.directory / "run.json", json.dumps(data, ensure_ascii=False) + "\n")

    @classmethod
    def read(cls, directory: Path) -> "RunRecord":
        try:
            record = cls.model_validate(parse_object(read_data(directory / "run.json")))
            if record.state.started_at is not None:
                datetime.fromtimestamp(record.state.started_at)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"Missing or invalid checkpoint for {directory.name}. Review its files manually.") from exc
        state = record.state
        if (state.run_id != directory.name or not Path(state.repository_path).is_absolute()
                or not Path(record.source_repository).is_absolute() or set(record.files) != set(state.modified_files)
                or (state.current_phase == Phase.FINISH) != record.verified
                or (record.status == "verified") != record.verified):
            raise ValueError(f"Inconsistent checkpoint for {directory.name}.")
        if record.verified and record.suite and state.test_result and suite_problem(
            record.suite, state.test_result, state.first_suite_result or state.baseline_result
        ):
            raise ValueError(f"Inconsistent verification results for {directory.name}.")
        if record.status == "running" and not run_active(Path(record.state.repository_path), directory.name):
            record.state.final_status = "interrupted"
            record.state.summary = "Run stopped before its final report. Review the saved edits before resuming."
        return record

    def overview(self) -> dict:
        """The history list needs no compiler diagnostics or test log parsing."""
        state = self.state
        return {
            "id": state.run_id, "status": self.status, "started_at": state.started_at,
            "repository": state.repository_path, "source_repository": self.source_repository,
            "task": redact(state.task), "modified_files": state.modified_files,
            "model_turns": state.llm_calls, "duration_seconds": self.elapsed, "scripted": self.scripted,
        }

    def details(self) -> dict:
        state = self.state
        baseline, current = state.baseline_result, state.test_result
        return {
            **self.overview(), "parent_id": self.parent_id,
            "phase": (state.failure_phase or state.current_phase).value,
            "base_commit": self.base_commit, "model": self.model, "max_iterations": state.max_iterations,
            "usage": vars(self.usage), "plan": state.plan,
            "tool_calls": state.tool_calls, "activity": state.activity if self.status == "running" else "",
            "verification_runs": state.verification_runs, "verified": self.verified, "suite": self.suite,
            "baseline_exit_code": baseline.exit_code if baseline else None,
            "baseline_summary": suite_summary(self.suite, baseline.stdout) if baseline else "",
            "test_summary": suite_summary(self.suite, current.stdout) if current else "",
            "exit_code": current.exit_code if current else None, "timed_out": current.timed_out if current else None,
            "verification_issue": state.verification_issue, "verify_command": self.verify_command,
            "image": self.image, "image_id": self.image_id, "summary": state.summary, "diagnostic": self.diagnostic(),
            "directory": str(self.directory),
        }

    def _usage_text(self) -> str:
        state, usage = self.state, self.usage
        label = "Scripted" if self.scripted else "Model"
        turns = f"{label} turns: {state.llm_calls}/{state.max_iterations}"
        if usage.requests:
            turns += f" · {usage.requests} HTTP requests ({usage.retries} retries)"
        if usage.reported_calls:
            turns += f" · {usage.total_tokens} tokens reported for {usage.reported_calls} turns"
        if (elapsed := self.elapsed) is not None:
            turns += f" · {elapsed:.1f}s"
        return turns

    def diagnostic(self) -> str:
        """Keep an actionable error when a model, interruption or provider supplied a generic reason."""
        test = self.state.test_result
        if not test or test.succeeded:
            return ""
        detail = display_text(diagnosis(test))
        return detail if detail not in self.state.summary else ""

    def _verification_lines(self) -> list[str]:
        state = self.state
        test = state.test_result
        verification = "no result for the current edits"
        if test:
            verification = "timed out" if test.timed_out else f"exit {test.exit_code}"
        if state.verification_issue:
            verification += " rejected: " + state.verification_issue
        lines = []
        if baseline := state.baseline_result:
            lines.append("Before edits: " + (suite_summary(self.suite, baseline.stdout) or f"exit {baseline.exit_code}"))
        lines.append(f"Verification: {verification} ({state.verification_runs} system runs)")
        if test and (counts := suite_summary(self.suite, test.stdout)):
            lines.append(f"{self.suite}: {counts}")
        if detail := self.diagnostic():
            lines.append("Diagnostic: " + detail)
        return lines

    def summary(self) -> str:
        state = self.state
        phase = state.failure_phase or state.current_phase
        label = {"running": "in progress", "interrupted": "interrupted"}.get(self.status, "failed")
        status = "Task completed" if self.verified else f"Task {label} during {phase.value}"
        lines = [f"Run {state.run_id}", f"Task: {display_text(state.task)}", f"Repository: {state.repository_path}",
                 f"Verification command: {self.verify_command}"]
        if self.parent_id:
            lines.append(f"Continued from: {self.parent_id}")
        if self.source_repository != state.repository_path:
            lines.append(f"Isolated from {self.source_repository} at {self.base_commit[:12]}")
        lines.append(status)
        if self.status == "running" and state.activity:
            lines.append("Current action: " + display_text(state.activity))
        if state.plan:
            lines.append("Plan: " + display_text(" / ".join(state.plan)))
        if state.summary:
            lines.append(f"{'Summary' if self.verified else 'Reason'}: {display_text(state.summary)}")
        lines.append(self._usage_text())
        lines.extend(self._verification_lines())
        paths = state.modified_files
        lines.append(f"Files modified ({len(paths)}): {', '.join(paths) or '(none)'}")
        if not self.verified and paths:
            lines.append("Unfinished changes remain in the working tree for review.")
        return redact("\n".join(lines))


def _verification_log(state: AgentState, independent: CommandResult | None = None) -> str:
    if not (state.baseline_result or state.verification_runs or independent):
        return ""
    lines = []
    if baseline := state.baseline_result:
        lines.extend([f"Baseline: exit {baseline.exit_code}, timed out: {baseline.timed_out}",
                      baseline.stdout, baseline.stderr])
    checks = (call for call in state.tool_history if call["phase"] == Phase.VERIFY)
    for number, call in enumerate(checks, 1):
        result = call["result"]
        command = result["output"] or {}
        lines.extend([f"Verification {number}: exit {command.get('exit_code')}, "
                      f"timed out: {command.get('timed_out', False)}",
                      command.get("stdout", ""), command.get("stderr") or result["error"] or ""])
        if issue := call.get("verification_issue"):
            lines.append("Rejected: " + issue)
    if independent:
        lines.extend([f"Independent verification: exit {independent.exit_code}, timed out: {independent.timed_out}",
                      independent.stdout, independent.stderr])
    return "\n".join(lines) + "\n" if lines else ""


def run_directories() -> list[Path]:
    root = home() / "runs"
    if root.is_symlink() or root.is_junction():
        raise ValueError("Refusing a linked run directory.")
    if not root.exists():
        return []
    runs = [path for path in root.iterdir() if re.fullmatch(r"[0-9a-f]{32}", path.name)
            and not path.is_symlink() and not path.is_junction() and path.is_dir()]
    return sorted(runs, key=lambda path: path.stat().st_mtime_ns, reverse=True)


def select_run(prefix: str | None, *, repo: Path | None = None) -> Path:
    candidates = run_directories()
    if prefix:
        if not re.fullmatch(r"[0-9a-fA-F]{4,32}", prefix):
            raise ValueError("Use at least four hexadecimal characters from an ID in 'autodev history'.")
        matches = [path for path in candidates if path.name.startswith(prefix.lower())]
        if len(matches) > 1:
            raise ValueError("Ambiguous run ID. Use a longer prefix from 'autodev history'.")
        if matches:
            return matches[0]
    elif repo is not None:
        for path in candidates:
            try:
                record = RunRecord.read(path)
            except (OSError, ValueError):
                continue
            if str(repo) in (record.source_repository, record.state.repository_path):
                return path
    elif candidates:
        return candidates[0]
    raise ValueError("No matching run. Check 'autodev history' for available IDs.")
