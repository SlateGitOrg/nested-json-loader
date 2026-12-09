"""JSON reading and writing that keeps every number exact."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def loads(text: str) -> Any:
    return json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)


def read_jsonl(path: str | Path) -> list[tuple[int, Any]]:
    """(1-based line number, document) for every non-blank line."""
    out = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if line.strip():
                out.append((n, loads(line)))
    return out


def dumps(value: Any, *, sort_keys: bool = False) -> str:
    """Compact JSON text; Decimals are written as plain numbers, never as strings."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (int, str)):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ",".join(dumps(v, sort_keys=sort_keys) for v in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items()) if sort_keys else value.items()
        body = ",".join(f"{json.dumps(k)}:{dumps(v, sort_keys=sort_keys)}" for k, v in items)
        return "{" + body + "}"
    raise TypeError(f"cannot serialise {type(value).__name__}")
