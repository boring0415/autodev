from enum import Enum
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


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
    # Collected before truncation, independently of the text sent to the model.
    test_cases: list[tuple[str, str]] | None = Field(
        default=None, validation_alias=AliasChoices("test_cases", "ctest_cases"),
    )

    @property
    def succeeded(self) -> bool:
        """Process status only. Accepting a patch also requires the independent suite checks."""
        return self.exit_code == 0 and not self.timed_out


class FileChange(BaseModel):
    """Enough to match a previous edit without storing another copy of the source."""

    before: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    after: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: int = Field(ge=0, le=0o7777)


class AgentState(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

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
    final_status: Literal["pending", "verified", "failed", "interrupted"] = "pending"
    activity: str = ""
    summary: str = ""
    run_id: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    duration_seconds: float | None = None
    llm_calls: int = 0
    tool_calls: int = 0
