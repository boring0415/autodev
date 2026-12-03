from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from ..workspace import ToolContext


@dataclass
class ToolResult:
    ok: bool
    output: Any = None
    error: str | None = None
    modified_files: list[str] = field(default_factory=list)

    def model_dump(self) -> dict:
        return asdict(self)


class Tool(Protocol):
    name: str

    def run(self, context: ToolContext, **arguments: Any) -> ToolResult: ...
