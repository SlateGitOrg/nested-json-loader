"""Flatten one JSON document into logical rows, independent of any physical schema.

Objects flatten into the row of their nearest enclosing array element (or the root); every
array becomes rows of a child table. A table is identified by the tuple of relative key paths
leading to it from the root: ``()`` is the root, ``(("line_items",),)`` its line items and
``(("line_items",), ("discount_allocations",))`` their discount allocations. An array that is
directly an array element has the empty relative path ``()``.

A cell is a value at a key path inside one row:

* ``v``    a scalar (bool, int, Decimal, str)
* ``json`` a JSON text standing in for an object that has no non-null leaf (``{}``)
* ``n``    the length of the array at that path (the child rows hold its elements)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .types import normalise_number

TableKey = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Cell:
    path: tuple[str, ...]
    kind: str
    value: Any


@dataclass
class Row:
    table: TableKey
    id: str
    parent_id: str | None
    root_id: str
    idx: int | None
    cells: list[Cell] = field(default_factory=list)


def key_text(value: Any) -> str:
    """Canonical text of a root key value; the root `_sl_id` hashes it.

    The text is all that identifies a root, so the integer 1 and the string "1" are the same key.
    """
    if isinstance(value, bool) or value is None or isinstance(value, (dict, list)):
        raise ValueError(f"unusable root key: {value!r}")
    if isinstance(value, float):
        value = Decimal(repr(value))
    if isinstance(value, (int, Decimal)):
        return str(normalise_number(value))
    return str(value)


def hash_id(*parts: object) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


def root_id_for(key: Any) -> str:
    return hash_id(key_text(key))


def child_id(parent_id: str, table: TableKey, idx: int) -> str:
    return hash_id(parent_id, json.dumps([list(p) for p in table], separators=(",", ":")), idx)


def _scalar(value: Any) -> Any:
    if isinstance(value, float):
        value = Decimal(repr(value))
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return normalise_number(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("strings containing NUL are not supported")
        return value
    return value


def shred_document(doc: dict[str, Any], key: Any) -> list[Row]:
    """Logical rows of one document, parents before children."""
    if not isinstance(doc, dict):
        raise ValueError("a root document must be a JSON object")
    root = root_id_for(key)
    rows: list[Row] = []
    top = Row((), root, None, root, None)
    rows.append(top)
    _object(top, doc, (), rows)
    return rows


def _object(row: Row, obj: dict[str, Any], prefix: tuple[str, ...], rows: list[Row]) -> None:
    for k, v in obj.items():
        _value(row, prefix + (k,), v, rows)


def _value(row: Row, path: tuple[str, ...], v: Any, rows: list[Row]) -> None:
    if v is None:
        return
    if isinstance(v, dict):
        before = len(row.cells)
        _object(row, v, path, rows)
        if len(row.cells) == before:
            row.cells.append(Cell(path, "json", "{}"))
    elif isinstance(v, list):
        row.cells.append(Cell(path, "n", len(v)))
        table = row.table + (path,)
        for i, el in enumerate(v):
            child = Row(table, child_id(row.id, table, i), row.id, row.root_id, i)
            rows.append(child)
            _value(child, (), el, rows)
    else:
        row.cells.append(Cell(path, "v", _scalar(v)))
