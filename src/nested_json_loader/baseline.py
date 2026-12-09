"""The naive flattener this project exists to replace.

It does what `json_normalize`-style flattening does when every array is exploded in one table:
sibling arrays are cross-joined, so a line item is repeated once per tracking number and revenue
is multiplied. It is kept so the tests and the README can show the error, and so the audit can
fail it on the same checks nested-json-loader passes.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

Row = dict[str, Any]


def _join(display: str, key: str) -> str:
    return f"{display}.{key}" if display else key


def _product(parts: list[list[Row]]) -> list[Row]:
    rows: list[Row] = [{}]
    for part in parts:
        rows = [{**a, **b} for a in rows for b in part]
    return rows


def _value(v: Any, display: str) -> list[Row]:
    if v is None:
        return [{}]
    if isinstance(v, dict):
        return _product([_value(c, _join(display, k)) for k, c in v.items()])
    if isinstance(v, list):
        return _elements(v, display)
    return [{display: v}]


def _elements(items: list[Any], display: str) -> list[Row]:
    if not items:
        return [{}]
    rows: list[Row] = []
    for el in items:
        if isinstance(el, dict):
            rows.extend(_value(el, display))
        elif isinstance(el, list):
            rows.extend(_elements(el, f"{display}.[]"))
        elif el is None:
            rows.append({})
        else:
            rows.append({f"{display}.[]": el})
    return rows


def flatten(doc: dict[str, Any]) -> list[Row]:
    """One wide row per combination of sibling array elements; an empty array is one empty row."""
    return _value(doc, "")


def naive_leaf_sums(docs: list[dict[str, Any]]) -> tuple[dict[str, Decimal], int]:
    """(sum of every numeric column over the flattened rows, number of rows)."""
    sums: dict[str, Decimal] = {}
    n = 0
    for doc in docs:
        for row in flatten(doc):
            n += 1
            for display, v in row.items():
                if isinstance(v, (int, Decimal)) and not isinstance(v, bool):
                    sums[display] = sums.get(display, Decimal(0)) + Decimal(v)
    return sums, n
