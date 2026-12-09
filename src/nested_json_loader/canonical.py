"""The one canonical form under which a rebuilt document equals its source.

* a key whose value is null equals a missing key
* numbers compare as Decimal values (1, 1.0 and 1E+0 are equal) and never equal booleans
* key order is ignored
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def canonicalise(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, Decimal)):
        return ("num", Decimal(value))
    if isinstance(value, float):
        return ("num", Decimal(repr(value)))
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, list):
        return ("arr", tuple(canonicalise(v) for v in value))
    if isinstance(value, dict):
        items = ((k, canonicalise(v)) for k, v in value.items())
        return ("obj", tuple(sorted((k, v) for k, v in items if v is not None)))
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")
