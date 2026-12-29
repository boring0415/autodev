"""One unambiguous JSON object per model action, response, settings file or checkpoint."""

import json
import sys
from typing import Any


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON keys are ambiguous.")
    return result


def parse_object(raw: str | bytes | bytearray) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_fields)
        if not isinstance(value, dict):
            raise ValueError("Expected one JSON object.")
        # Python's decoder also accepts lone surrogates and non-finite floats.
        # Reject both before the data can reach a UTF-8 file or the next request.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except RecursionError:
        raise ValueError("JSON nesting is too deep.") from None
    return value


def print_json(value: object) -> None:
    """Keep machine results valid even on terminals without Unicode support."""
    encoding = getattr(sys.stdout, "encoding", "") or ""
    print(json.dumps(value, ensure_ascii=encoding.lower() not in {"utf8", "utf-8"}, allow_nan=False))
