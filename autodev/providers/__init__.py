from typing import Any, Protocol


class LLMProvider(Protocol):
    def generate(self, messages: list[dict[str, str]]) -> str: ...


class ProviderError(ValueError):
    """A provider failure whose message is safe to show to a user."""


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Do not let a later duplicate field silently replace a completion or action."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys are ambiguous.")
    return result
