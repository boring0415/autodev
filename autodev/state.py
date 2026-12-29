from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Phase(str, Enum):
    ANALYZE = "ANALYZE"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    VERIFY = "VERIFY"
    REFLECT = "REFLECT"
    FINISH = "FINISH"
    FAILED = "FAILED"


class CommandResult(BaseModel):
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = Field(default=None, strict=True)
    timed_out: bool = Field(default=False, strict=True)
    # Only populated for long CTest logs. Never included in model observations.
    ctest_cases: list[tuple[str, str]] | None = None


class FileChange(BaseModel):
    """Enough to match a previous edit without storing another copy of the source."""

    before: str | None
    after: str
    mode: int


class AgentState(BaseModel):
    task: str
    repository_path: str
    max_iterations: int = Field(default=16, gt=0)
    iteration: int = 0
    current_phase: Phase = Phase.ANALYZE
    failure_phase: Phase | None = None
    plan: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    tool_history: list[dict[str, Any]] = Field(default_factory=list)
    last_command_result: CommandResult | None = None
    baseline_result: CommandResult | None = None
    # If the baseline failed to build, retain the first suite that did execute.
    first_suite_result: CommandResult | None = None
    test_result: CommandResult | None = None
    verification_issue: str = ""
    verification_runs: int = 0
    verification_passed: bool = False
    final_status: str = "pending"
    summary: str = ""
    run_id: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    duration_seconds: float | None = None
    llm_calls: int = 0
    tool_calls: int = 0
