"""Batch loader: root-key merge, additive schema evolution and idempotent reloads.

A document replaces the stored version of the same root key when its ``updated_at`` is newer, or
equal and later in load order; the replaced root's whole subtree is deleted by ``_sl_root_id``
and the new one inserted. An older document is skipped and counted. Loading one batch twice
therefore leaves every table unchanged. The batch runs in one transaction.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from . import jsonio, views
from .schema import SYS_COLUMNS, Change, Registry, create_meta_tables, quote
from .shred import key_text, root_id_for, shred_document


class LoadError(ValueError):
    pass


@dataclass
class LoadResult:
    batch: int
    docs: int
    loaded: int
    skipped: int
    replaced: int
    rows: dict[str, int] = field(default_factory=dict)
    changes: list[Change] = field(default_factory=list)


def version_key(value: Any) -> tuple:
    """Total order over `updated_at` values: missing < numbers < timestamps < other text."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return (1, Decimal(value))
    if isinstance(value, str):
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            return (3, value)
        if ts.tzinfo is not None:
            ts = ts.astimezone(UTC).replace(tzinfo=None)
        return (2, ts)
    raise LoadError(f"unusable updated_at value: {value!r}")


def get_path(doc: dict[str, Any], dotted: str) -> Any:
    node: Any = doc
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _meta(con: duckdb.DuckDBPyConnection, root: str, key: str, updated_at: str | None) -> None:
    wanted = {"root": root, "key": key, "updated_at": updated_at or ""}
    stored = dict(con.execute("SELECT name, value FROM _sl_meta").fetchall())
    if not stored:
        con.executemany("INSERT INTO _sl_meta VALUES (?, ?)", list(wanted.items()))
    elif stored != wanted:
        raise LoadError(f"database was created with {stored}, not {wanted}")


def load_documents(
    con: duckdb.DuckDBPyConnection,
    docs: Iterable[tuple[int, Any]],
    *,
    root: str,
    key: str,
    updated_at: str | None = None,
) -> LoadResult:
    """Load one batch of ``(line number, document)`` pairs."""
    create_meta_tables(con)
    _meta(con, root, key, updated_at)
    registry = Registry.load(con, root)
    batch = con.execute("SELECT coalesce(max(batch), 0) + 1 FROM _sl_batches").fetchone()[0]

    best: dict[str, tuple[tuple, int, dict[str, Any], Any, Any]] = {}
    total = skipped = 0
    for line, doc in docs:
        total += 1
        if not isinstance(doc, dict):
            raise LoadError(f"line {line}: a document must be a JSON object")
        key_value = get_path(doc, key)
        try:
            kt = key_text(key_value)
        except ValueError as exc:
            raise LoadError(f"line {line}: {exc}") from exc
        stamp = get_path(doc, updated_at) if updated_at else None
        entry = (version_key(stamp), line, doc, key_value, stamp)
        current = best.get(kt)
        if current is None or entry[:2] >= current[:2]:
            skipped += current is not None
            best[kt] = entry
        else:
            skipped += 1

    stored = {}
    if best:
        found = con.execute(
            "SELECT key_text, updated_at FROM _sl_roots WHERE key_text IN (SELECT unnest(?))",
            [list(best)],
        ).fetchall()
        stored = {k: version_key(jsonio.loads(u)) for k, u in found}
    replaced_ids: list[str] = []
    for kt in sorted(best):
        if kt in stored:
            if stored[kt] > best[kt][0]:
                del best[kt]
                skipped += 1
            else:
                replaced_ids.append(root_id_for(best[kt][3]))

    winners = sorted(best.values(), key=lambda e: e[1])
    pending: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
    for _, line, doc, key_value, _ in winners:
        try:
            shredded = shred_document(doc, key_value)
        except ValueError as exc:
            raise LoadError(f"line {line}: {exc}") from exc
        for row in shredded:
            table = registry.table_for(row.table)
            values = dict(registry.place(table, c) for c in row.cells)
            pending.setdefault(table.name, []).append((row, values))

    con.execute("BEGIN")
    try:
        views.drop_views(con, registry)
        registry.apply_ddl(con)
        _replace_subtrees(con, registry, replaced_ids)
        _insert_rows(con, registry, pending)
        _record_roots(con, best, batch)
        changes = registry.changes()
        _record_history(con, batch, changes)
        con.execute(
            "INSERT INTO _sl_batches VALUES (?, ?, ?, ?, ?)",
            [batch, "", total, len(best), skipped],
        )
        registry.save(con)
        views.create_views(con, registry)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise

    rows = {
        t.name: con.execute(f"SELECT count(*) FROM {quote(t.name)}").fetchone()[0]
        for t in registry.tables.values()
    }
    return LoadResult(batch, total, len(best), skipped, len(replaced_ids), rows, changes)


def load_file(
    con: duckdb.DuckDBPyConnection,
    path: str | Path,
    *,
    root: str,
    key: str,
    updated_at: str | None = None,
) -> LoadResult:
    result = load_documents(con, jsonio.read_jsonl(path), root=root, key=key, updated_at=updated_at)
    con.execute(
        "UPDATE _sl_batches SET source = ? WHERE batch = ?", [Path(path).name, result.batch]
    )
    return result


def _replace_subtrees(
    con: duckdb.DuckDBPyConnection, registry: Registry, root_ids: list[str]
) -> None:
    if not root_ids:
        return
    for table in registry.tables.values():
        con.execute(
            f"DELETE FROM {quote(table.name)} WHERE _sl_root_id IN (SELECT unnest(?))",
            [root_ids],
        )


def _insert_rows(
    con: duckdb.DuckDBPyConnection, registry: Registry, pending: dict[str, list]
) -> None:
    for table in registry.tables.values():
        entries = pending.get(table.name)
        if not entries:
            continue
        data_cols = list(table.columns)
        names = [n for n, _ in SYS_COLUMNS] + data_cols
        sql = (
            f"INSERT INTO {quote(table.name)} ({', '.join(quote(n) for n in names)}) "
            f"VALUES ({', '.join('?' for _ in names)})"
        )
        batch_rows = [
            (row.id, row.parent_id, row.root_id, row.idx, *(values.get(c) for c in data_cols))
            for row, values in entries
        ]
        con.executemany(sql, batch_rows)


def _record_roots(con: duckdb.DuckDBPyConnection, best: dict[str, tuple], batch: int) -> None:
    if not best:
        return
    con.execute("DELETE FROM _sl_roots WHERE key_text IN (SELECT unnest(?))", [list(best)])
    rows = []
    for kt, (_, line, _, key_value, stamp) in best.items():
        rows.append((kt, root_id_for(key_value), jsonio.dumps(stamp), batch, line))
    con.executemany("INSERT INTO _sl_roots VALUES (?, ?, ?, ?, ?)", rows)


def _record_history(con: duckdb.DuckDBPyConnection, batch: int, changes: list[Change]) -> None:
    seq = con.execute("SELECT coalesce(max(seq), 0) FROM _sl_schema_history").fetchone()[0]
    rows = [
        (seq + i, batch, c.table, c.column, c.type, c.kind, c.detail)
        for i, c in enumerate(changes, 1)
    ]
    if rows:
        con.executemany("INSERT INTO _sl_schema_history VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
