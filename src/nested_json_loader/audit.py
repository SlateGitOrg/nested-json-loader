"""Fan-out audit: tie the tables back to the raw documents.

* every array path: sum of the parent's ``__n`` column = child row count = number of array
  elements in the latest raw documents
* every numeric leaf path: the sum over the latest raw documents = the sum in its table
  (base column plus numeric variants)

The same leaf-sum check run against the naive flattener fails as soon as two sibling arrays
exist, which is the point of keeping that flattener around.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import duckdb

from . import jsonio
from .baseline import flatten
from .load import get_path, version_key
from .schema import Registry, leaf_display, quote
from .shred import key_text


@dataclass(frozen=True)
class ArrayCheck:
    path: str
    rows: int
    length_sum: int
    raw: int

    @property
    def ok(self) -> bool:
        return self.rows == self.length_sum == self.raw


@dataclass(frozen=True)
class LeafCheck:
    path: str
    raw: Decimal
    other: Decimal

    @property
    def ok(self) -> bool:
        return self.raw == self.other


@dataclass
class AuditReport:
    arrays: list[ArrayCheck]
    leaves: list[LeafCheck]

    @property
    def ok(self) -> bool:
        return all(a.ok for a in self.arrays) and all(c.ok for c in self.leaves)


def latest_documents(
    docs: list[dict[str, Any]], key: str, updated_at: str | None
) -> list[dict[str, Any]]:
    """The newest version of every root key; ties go to the later document."""
    best: dict[str, tuple[tuple, int, dict[str, Any]]] = {}
    for order, doc in enumerate(docs):
        kt = key_text(get_path(doc, key))
        vk = version_key(get_path(doc, updated_at) if updated_at else None)
        if kt not in best or (vk, order) >= best[kt][:2]:
            best[kt] = (vk, order, doc)
    return [v[2] for _, v in sorted(best.items(), key=lambda kv: kv[1][1])]


def read_sources(paths: list[Any]) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for path in paths:
        docs.extend(doc for _, doc in jsonio.read_jsonl(path))
    return docs


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, Decimal)) and not isinstance(v, bool)


def raw_stats(docs: list[dict[str, Any]]) -> tuple[dict[str, Decimal], dict[str, int]]:
    """(numeric leaf sums, array element counts) of raw documents, keyed by display path."""
    sums: dict[str, Decimal] = {}
    arrays: dict[str, int] = {}

    def walk(v: Any, display: str) -> None:
        if isinstance(v, dict):
            for k, c in v.items():
                walk(c, f"{display}.{k}" if display else k)
        elif isinstance(v, list):
            arrays[display] = arrays.get(display, 0) + len(v)
            for el in v:
                if isinstance(el, dict):
                    walk(el, display)
                elif isinstance(el, list):
                    walk(el, f"{display}.[]")
                else:
                    leaf(f"{display}.[]", el)
        else:
            leaf(display, v)

    def leaf(display: str, v: Any) -> None:
        if _is_number(v):
            sums[display] = sums.get(display, Decimal(0)) + Decimal(v)

    for doc in docs:
        walk(doc, "")
    return sums, arrays


def table_stats(
    con: duckdb.DuckDBPyConnection, registry: Registry
) -> tuple[dict[str, Decimal], dict[str, tuple[int, int]]]:
    """(numeric leaf sums, {array path: (child rows, sum of the parent's length column)})."""
    sums: dict[str, Decimal] = {}
    arrays: dict[str, tuple[int, int]] = {}
    for table in registry.tables.values():
        if table.key:
            rows = con.execute(f"SELECT count(*) FROM {quote(table.name)}").fetchone()[0]
            parent = registry.parent_of(table)
            col = parent.length_column(table.key[-1])
            total = con.execute(
                f"SELECT coalesce(sum({quote(col.name)}), 0) FROM {quote(parent.name)}"
            )
            arrays[".".join(".".join(r) if r else "[]" for r in table.key)] = (
                int(rows),
                int(total.fetchone()[0]),
            )
        for col in table.columns.values():
            if col.kind != "leaf":
                continue
            display = leaf_display(table.key, col.path)
            if col.role == "json":
                found = con.execute(
                    f"SELECT {quote(col.name)} FROM {quote(table.name)} "
                    f"WHERE {quote(col.name)} IS NOT NULL"
                ).fetchall()
                for (text,) in found:
                    v = jsonio.loads(text)
                    if _is_number(v):
                        sums[display] = sums.get(display, Decimal(0)) + Decimal(v)
            elif col.type.is_numeric:
                (total,) = con.execute(
                    f"SELECT sum({quote(col.name)}) FROM {quote(table.name)}"
                ).fetchone()
                if total is not None or display not in sums:
                    sums[display] = sums.get(display, Decimal(0)) + Decimal(total or 0)
    return sums, arrays


def leaf_checks(raw: dict[str, Decimal], other: dict[str, Decimal]) -> list[LeafCheck]:
    zero = Decimal(0)
    return [
        LeafCheck(p, raw.get(p, zero), other.get(p, zero)) for p in sorted(set(raw) | set(other))
    ]


def audit(
    con: duckdb.DuckDBPyConnection, registry: Registry, docs: list[dict[str, Any]]
) -> AuditReport:
    """Audit the tables against the latest version of ``docs`` (already de-duplicated)."""
    raw_sums, raw_arrays = raw_stats(docs)
    table_sums, table_arrays = table_stats(con, registry)
    arrays = [
        ArrayCheck(p, rows, n, raw_arrays.get(p, 0))
        for p, (rows, n) in sorted(table_arrays.items())
    ]
    return AuditReport(arrays, leaf_checks(raw_sums, table_sums))


# -- revenue ---------------------------------------------------------------------------------


def to_decimal(v: Any) -> Decimal | None:
    """A number, or a string that is one; None for anything else ("N/A", null, booleans)."""
    if _is_number(v):
        return Decimal(v)
    if isinstance(v, str):
        try:
            d = Decimal(v.strip())
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def revenue_raw(docs: list[dict[str, Any]], array: str, price: str, qty: str) -> Decimal:
    total = Decimal(0)
    for doc in docs:
        items = get_path(doc, array)
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            p, q = to_decimal(item.get(price)), to_decimal(item.get(qty))
            if p is not None and q is not None:
                total += p * q
    return total


# Column roles that can hold a number or a numeric string, in the order a row is read.
_VALUE_ROLES = ("base", "bigint", "decimal", "text")


def revenue_tables(
    con: duckdb.DuckDBPyConnection, registry: Registry, array: str, price: str, qty: str
) -> Decimal:
    """Sum of price x quantity over the table rows, where numeric text counts as its number.

    A value sits in exactly one of the base column and its bigint, decimal and text variants, so
    each field is read from whichever of them is set. This holds whether the first batch carried
    numbers (numeric base, text variant) or text (VARCHAR base, numeric variants).
    """
    table = registry.by_display(array)
    fields = []
    for name in (price, qty):
        cols = [c for role in _VALUE_ROLES if (c := table.leaf((name,), role)) is not None]
        if not cols:
            return Decimal(0)
        fields.append(cols)
    select = ", ".join(quote(c.name) for cols in fields for c in cols)
    total = Decimal(0)
    for row in con.execute(f"SELECT {select} FROM {quote(table.name)}").fetchall():
        values = []
        at = 0
        for cols in fields:
            cells = row[at : at + len(cols)]
            at += len(cols)
            values.append(to_decimal(next((v for v in cells if v is not None), None)))
        if values[0] is not None and values[1] is not None:
            total += values[0] * values[1]
    return total


def revenue_naive(docs: list[dict[str, Any]], array: str, price: str, qty: str) -> Decimal:
    total = Decimal(0)
    for doc in docs:
        for row in flatten(doc):
            p, q = to_decimal(row.get(f"{array}.{price}")), to_decimal(row.get(f"{array}.{qty}"))
            if p is not None and q is not None:
                total += p * q
    return total
