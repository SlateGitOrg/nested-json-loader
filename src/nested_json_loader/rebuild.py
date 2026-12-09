"""Rebuild source documents from the tables, using the key paths stored in the registry."""

from __future__ import annotations

from typing import Any

import duckdb

from . import jsonio
from .schema import Registry, Table, quote
from .shred import root_id_for


class RebuildError(RuntimeError):
    pass


def _decode_leaf(role: str, value: Any) -> Any:
    return jsonio.loads(value) if role == "json" else value


def _fetch(con: duckdb.DuckDBPyConnection, registry: Registry, root_id: str):
    rows: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for table in registry.tables.values():
        cur = con.execute(
            f"SELECT * FROM {quote(table.name)} WHERE _sl_root_id = ? ORDER BY _sl_idx, _sl_id",
            [root_id],
        )
        names = [d[0] for d in cur.description]
        for values in cur.fetchall():
            row = dict(zip(names, values, strict=True))
            rows.setdefault((table.name, row["_sl_parent_id"]), []).append(row)
    return rows


def _decode(
    registry: Registry,
    table: Table,
    row: dict[str, Any],
    rows: dict[tuple[str, str | None], list[dict[str, Any]]],
    *,
    element: bool,
) -> Any:
    cells: dict[tuple[str, ...], tuple[str, Any]] = {}
    for col in table.columns.values():
        value = row.get(col.name)
        if value is None:
            continue
        if col.kind == "n":
            cells[col.path] = ("n", value)
        else:
            cells[col.path] = ("v", _decode_leaf(col.role, value))

    def build(path: tuple[str, ...], kind: str, value: Any) -> Any:
        if kind == "v":
            return value
        child = registry.tables[table.key + (path,)]
        kids = rows.get((child.name, row["_sl_id"]), [])
        if len(kids) != value:
            raise RebuildError(f"{table.name}.{'.'.join(path)}: length {value}, {len(kids)} rows")
        return [_decode(registry, child, k, rows, element=True) for k in kids]

    if element:
        if () in cells:
            return build((), *cells.pop(()))
        if not cells:
            return None
    out: dict[str, Any] = {}
    for path, (kind, value) in cells.items():
        node = out
        for part in path[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise RebuildError(f"{table.name}: {'.'.join(path)} collides with a value")
        node[path[-1]] = build(path, kind, value)
    return out


def rebuild_document(con: duckdb.DuckDBPyConnection, registry: Registry, key: Any) -> Any:
    """The document stored for root key ``key``, or None when no such root exists."""
    root_id = root_id_for(key)
    rows = _fetch(con, registry, root_id)
    root = registry.tables[()]
    top = rows.get((root.name, None), [])
    if not top:
        return None
    return _decode(registry, root, top[0], rows, element=False)
