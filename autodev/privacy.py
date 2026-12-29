"""Keep the configured model credential out of child processes and project data."""

import os
import re


def child_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key != "LLM_API_KEY"}


def api_key() -> str:
    return os.environ.get("LLM_API_KEY", "").strip()


def redact(text: str) -> str:
    key = api_key()
    if not key:
        return text
    if len(key) < 8:
        # Local endpoints often accept placeholders such as "x". Preserve words like "exit".
        return re.sub(r"(?<!\w)" + re.escape(key) + r"(?!\w)", "[redacted]", text)
    return text.replace(key, "[redacted]")


def check_public(value: object, where: str) -> None:
    """Reject a key in an operation instead of silently rewriting files, paths or commands."""
    key = api_key()
    if not key:
        return

    def exposed(item: object) -> bool:
        if isinstance(item, str):
            if key not in item:
                return False
            if len(key) >= 8:
                return True
            return bool(re.search(r"(?i:\bBearer\s+|\b(?:LLM_API_KEY|api[_-]?key)\s*[:=]\s*['\"]?)"
                                  + re.escape(key) + r"(?!\w)", item))
        if isinstance(item, dict):
            return any(exposed(k) or exposed(v) for k, v in item.items())
        if isinstance(item, (list, tuple)):
            return any(exposed(x) for x in item)
        return False

    if exposed(value):
        raise ValueError(f"Remove the API key from {where}. Keep LLM_API_KEY in the environment only.")
