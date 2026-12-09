"""The schema registry: which tables and columns exist, and how a value finds its column.

DDL is additive. A column is created, or widened with ``ALTER COLUMN TYPE`` along a lossless
lattice edge. Anything the lattice cannot widen into is written to a variant column
``<column>__v_<bool|bigint|decimal|text|json>`` so no value is ever coerced or dropped.

Every physical table and column name is allocated here. Names that collide case-insensitively
(DuckDB identifiers) or with the reserved ``_sl_`` prefix get a deterministic hash suffix and
the rename is recorded. The key paths behind each name are persisted in ``_sl_tables`` and
``_sl_columns``, so rebuilding never depends on parsing a name.

History conventions: a table created in a batch is one ``table_added`` event and its columns
(including the length column its parent gains) are not listed separately; later changes to
existing tables are ``column_added``, ``variant_added`` and ``widened`` events.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import duckdb

from .shred import Cell, TableKey
from .types import (
    BIGINT,
    BOOL,
    CONFLICT,
    VARCHAR,
    Type,
    decimal_type,
    duckdb_type,
    infer_type,
    join_exact,
    parse_type,
    value_fits,
)

SYS_COLUMNS = (
    ("_sl_id", "VARCHAR"),
    ("_sl_parent_id", "VARCHAR"),
    ("_sl_root_id", "VARCHAR"),
    ("_sl_idx", "BIGINT"),
)
RESERVED_PREFIX = "_sl_"
VARIANT_ROLES = ("bool", "bigint", "decimal", "text", "json")
LEAF_ROLES = ("base", *VARIANT_ROLES)
_ROLE_TYPE = {"bool": BOOL, "bigint": BIGINT, "text": VARCHAR, "json": VARCHAR}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class Change:
    table: str
    column: str | None
    type: str | None
    kind: str
    detail: str = ""


@dataclass
class Column:
    name: str
    kind: str  # "leaf" or "n"
    path: tuple[str, ...]
    role: str  # "base", a variant role, or "n"
    type: Type


@dataclass
class Table:
    key: TableKey
    name: str
    columns: dict[str, Column] = field(default_factory=dict)
    stems: dict[tuple[str, ...], str] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)
    slots: dict[tuple[str, tuple[str, ...], str], Column] = field(default_factory=dict)
    prefixes: set[tuple[str, ...]] = field(default_factory=set)  # paths that hold an object

    def remember(self, col: Column) -> None:
        self.columns[col.name] = col
        self.slots[(col.kind, col.path, col.role)] = col
        for i in range(1, len(col.path)):
            self.prefixes.add(col.path[:i])

    def leaf(self, path: tuple[str, ...], role: str) -> Column | None:
        return self.slots.get(("leaf", path, role))

    def length_column(self, path: tuple[str, ...]) -> Column | None:
        return self.slots.get(("n", path, "n"))


def _short_hash(ident: object) -> str:
    return hashlib.sha1(json.dumps(ident).encode("utf-8")).hexdigest()[:6]


def json_text(value: Any) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def role_of(t: Type) -> str:
    return {"BOOL": "bool", "BIGINT": "bigint", "DECIMAL": "decimal", "VARCHAR": "text"}[t.kind]


def display_of(key: TableKey) -> str:
    """Dotted path of a table, as used by the audit (`line_items.discount_allocations`)."""
    return ".".join(".".join(rel) if rel else "[]" for rel in key)


def leaf_display(table_key: TableKey, path: tuple[str, ...]) -> str:
    base = display_of(table_key)
    leaf = ".".join(path) if path else "[]"
    return f"{base}.{leaf}" if base else leaf


class Registry:
    def __init__(self, root_name: str) -> None:
        if root_name.lower().startswith(RESERVED_PREFIX):
            raise ValueError(f"root table name may not start with {RESERVED_PREFIX!r}")
        self.root_name = root_name
        self.tables: dict[TableKey, Table] = {}
        self._table_names: set[str] = set()
        self.new_tables: list[Table] = []
        self.new_columns: list[tuple[Table, Column, bool]] = []
        self._old_types: dict[tuple[str, str], Type] = {}
        self._widened: dict[tuple[str, str], tuple[Table, Column]] = {}
        self._renames: list[Change] = []

    # -- name allocation -------------------------------------------------------------------

    def _table_taken(self, name: str) -> bool:
        low = name.lower()
        return (
            low.startswith(RESERVED_PREFIX)
            or low in self._table_names
            or f"{low}_typed" in self._table_names
            or low.endswith("_typed")
            and low[: -len("_typed")] in self._table_names
        )

    def _register_table_name(self, name: str) -> None:
        self._table_names.add(name.lower())
        self._table_names.add(f"{name.lower()}_typed")

    def _alloc_table(self, desired: str, key: TableKey) -> str:
        name = desired or "_"
        if self._table_taken(name):
            suffix = _short_hash(["table", [list(p) for p in key]])
            name = f"{desired}_{suffix}"
            i = 2
            while self._table_taken(name):
                name = f"{desired}_{suffix}_{i}"
                i += 1
            self._renames.append(Change(name, None, None, "renamed", f"{desired} -> {name}"))
        self._register_table_name(name)
        return name

    def _alloc_column(self, table: Table, desired: str, ident: object) -> str:
        def taken(n: str) -> bool:
            return n.lower() in table.used or n.lower().startswith(RESERVED_PREFIX)

        name = desired or "_"
        if taken(name):
            suffix = _short_hash(["column", ident])
            stem = f"k{desired}" if desired.lower().startswith(RESERVED_PREFIX) else desired
            name = f"{stem}_{suffix}"
            i = 2
            while taken(name):
                name = f"{stem}_{suffix}_{i}"
                i += 1
            self._renames.append(Change(table.name, name, None, "renamed", f"{desired} -> {name}"))
        table.used.add(name.lower())
        return name

    # -- tables ----------------------------------------------------------------------------

    def table_for(self, key: TableKey) -> Table:
        found = self.tables.get(key)
        if found:
            return found
        if not key:
            desired = self.root_name
        else:
            parent = self.tables[key[:-1]]
            desired = "__".join([parent.name, *(key[-1] or ("item",))])
        table = Table(key, self._alloc_table(desired, key))
        for name, _ in SYS_COLUMNS:
            table.used.add(name)
        self.tables[key] = table
        self.new_tables.append(table)
        return table

    def parent_of(self, table: Table) -> Table | None:
        return self.tables.get(table.key[:-1]) if table.key else None

    def children_of(self, table: Table) -> list[Table]:
        n = len(table.key)
        return [t for k, t in self.tables.items() if len(k) == n + 1 and k[:n] == table.key]

    def by_name(self, name: str) -> Table:
        for t in self.tables.values():
            if t.name == name:
                return t
        raise KeyError(name)

    def by_display(self, display: str) -> Table:
        for t in self.tables.values():
            if display_of(t.key) == display:
                return t
        raise KeyError(display)

    # -- columns ---------------------------------------------------------------------------

    def _stem(self, table: Table, path: tuple[str, ...]) -> str:
        stem = table.stems.get(path)
        if stem is None:
            stem = self._alloc_column(table, "__".join(path) if path else "value", ["stem", path])
            table.stems[path] = stem
        return stem

    def _add_column(
        self,
        table: Table,
        kind: str,
        path: tuple[str, ...],
        role: str,
        type_: Type,
        *,
        silent: bool = False,
    ) -> Column:
        stem = self._stem(table, path)
        if role == "base":
            name = stem
        elif role == "n":
            name = self._alloc_column(table, f"{stem}__n", [kind, path, role])
        else:
            name = self._alloc_column(table, f"{stem}__v_{role}", [kind, path, role])
        col = Column(name, kind, path, role, type_)
        table.remember(col)
        self.new_columns.append((table, col, silent))
        return col

    def _widen(self, table: Table, col: Column, new_type: Type) -> None:
        self._old_types.setdefault((table.name, col.name), col.type)
        col.type = new_type
        self._widened[(table.name, col.name)] = (table, col)

    # -- placement -------------------------------------------------------------------------

    def place(self, table: Table, cell: Cell) -> tuple[str, Any]:
        """Physical column and the value to store for one cell, growing the schema if needed."""
        if cell.kind == "n":
            child_key = table.key + (cell.path,)
            fresh = child_key not in self.tables
            self.table_for(child_key)
            col = table.length_column(cell.path)
            if col is None:
                col = self._add_column(table, "n", cell.path, "n", BIGINT, silent=fresh)
            return col.name, cell.value
        if cell.kind == "json":
            return self._variant(table, cell.path, "json", VARCHAR, cell.value)
        value = cell.value
        vt = infer_type(value)
        if vt == CONFLICT:
            return self._variant(table, cell.path, "json", VARCHAR, json_text(value))
        base = table.leaf(cell.path, "base")
        if base is None and cell.path in table.prefixes:
            # a scalar where an object was flattened: it never becomes the object's column
            return self._variant(table, cell.path, role_of(vt), vt, value)
        if base is None:
            base = self._add_column(table, "leaf", cell.path, "base", vt)
            return base.name, value
        if value_fits(base.type, value):
            return base.name, value
        joined = join_exact(base.type, vt)
        if joined != CONFLICT:
            self._widen(table, base, joined)
            return base.name, value
        return self._variant(table, cell.path, role_of(vt), vt, value)

    def _variant(
        self, table: Table, path: tuple[str, ...], role: str, vt: Type, value: Any
    ) -> tuple[str, Any]:
        col = table.leaf(path, role)
        if col is None:
            col_type = vt if role == "decimal" else _ROLE_TYPE[role]
            col = self._add_column(table, "leaf", path, role, col_type)
            return col.name, value
        if role == "decimal" and not value_fits(col.type, value):
            joined = join_exact(col.type, vt)
            if joined == CONFLICT:
                return self._variant(table, path, "json", VARCHAR, json_text(value))
            self._widen(table, col, joined)
        return col.name, value

    # -- history ---------------------------------------------------------------------------

    def changes(self) -> list[Change]:
        new_table_names = {t.name for t in self.new_tables}
        fresh = {(t.name, c.name) for t, c, _ in self.new_columns}
        out = [
            Change(t.name, None, None, "table_added", f"columns={len(t.columns)}")
            for t in self.new_tables
        ]
        for table, col, silent in self.new_columns:
            if silent or table.name in new_table_names:
                continue
            kind = "column_added" if col.role == "base" else "variant_added"
            out.append(Change(table.name, col.name, duckdb_type(col.type), kind))
        for (tname, cname), (_, col) in sorted(self._widened.items()):
            old = self._old_types[(tname, cname)]
            if (tname, cname) in fresh or old == col.type:
                continue
            detail = f"{duckdb_type(old)} -> {duckdb_type(col.type)}"
            out.append(Change(tname, cname, duckdb_type(col.type), "widened", detail))
        out.extend(self._renames)
        return out

    @property
    def dirty(self) -> bool:
        return bool(self.new_tables or self.new_columns or self._widened or self._renames)

    # -- DDL and persistence ---------------------------------------------------------------

    def apply_ddl(self, con: duckdb.DuckDBPyConnection) -> None:
        created = {t.name for t in self.new_tables}
        for t in self.new_tables:
            cols = [f"{quote(n)} {ty}" for n, ty in SYS_COLUMNS]
            cols += [f"{quote(c.name)} {duckdb_type(c.type)}" for c in t.columns.values()]
            con.execute(f"CREATE TABLE {quote(t.name)} ({', '.join(cols)})")
        for table, col, _ in self.new_columns:
            if table.name not in created:
                ddl = f"ALTER TABLE {quote(table.name)} ADD COLUMN {quote(col.name)}"
                con.execute(f"{ddl} {duckdb_type(col.type)}")
        fresh = {(t.name, c.name) for t, c, _ in self.new_columns}
        for (tname, cname), (_, col) in sorted(self._widened.items()):
            if (tname, cname) in fresh or self._old_types[(tname, cname)] == col.type:
                continue
            con.execute(
                f"ALTER TABLE {quote(tname)} ALTER COLUMN {quote(cname)} "
                f"SET DATA TYPE {duckdb_type(col.type)}"
            )

    def save(self, con: duckdb.DuckDBPyConnection) -> None:
        con.execute("DELETE FROM _sl_tables")
        con.execute("DELETE FROM _sl_columns")
        for seq, t in enumerate(self.tables.values()):
            parent = self.parent_of(t)
            key_json = json.dumps([list(p) for p in t.key])
            con.execute(
                "INSERT INTO _sl_tables VALUES (?, ?, ?, ?)",
                [seq, t.name, key_json, parent.name if parent else None],
            )
        rows = []
        for t in self.tables.values():
            for path, stem in t.stems.items():
                rows.append((t.name, stem, "stem", json.dumps(list(path)), "stem", ""))
            for c in t.columns.values():
                rows.append(
                    (t.name, c.name, c.kind, json.dumps(list(c.path)), c.role, duckdb_type(c.type))
                )
        for seq, row in enumerate(rows):
            con.execute("INSERT INTO _sl_columns VALUES (?, ?, ?, ?, ?, ?, ?)", [seq, *row])

    @classmethod
    def load(cls, con: duckdb.DuckDBPyConnection, root_name: str) -> Registry:
        reg = cls(root_name)
        tables = con.execute("SELECT table_name, path_json FROM _sl_tables ORDER BY seq").fetchall()
        for name, key_json in tables:
            key: TableKey = tuple(tuple(p) for p in json.loads(key_json))
            t = Table(key, name)
            for sysname, _ in SYS_COLUMNS:
                t.used.add(sysname)
            reg.tables[key] = t
            reg._register_table_name(name)
        by_name = {t.name: t for t in reg.tables.values()}
        cols = con.execute(
            "SELECT table_name, column_name, kind, path_json, role, type "
            "FROM _sl_columns ORDER BY seq"
        ).fetchall()
        for tname, cname, kind, path_json, role, type_name in cols:
            t = by_name[tname]
            path = tuple(json.loads(path_json))
            t.used.add(cname.lower())
            if kind == "stem":
                t.stems[path] = cname
                continue
            col = Column(cname, kind, path, role, parse_type(type_name))
            t.remember(col)
        return reg


def create_meta_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS _sl_meta (name VARCHAR, value VARCHAR)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS _sl_tables "
        "(seq BIGINT, table_name VARCHAR, path_json VARCHAR, parent_name VARCHAR)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS _sl_columns (seq BIGINT, table_name VARCHAR, "
        "column_name VARCHAR, kind VARCHAR, path_json VARCHAR, role VARCHAR, type VARCHAR)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS _sl_schema_history (seq BIGINT, batch BIGINT, "
        "table_name VARCHAR, column_name VARCHAR, type VARCHAR, change VARCHAR, detail VARCHAR)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS _sl_roots (key_text VARCHAR, root_id VARCHAR, "
        "updated_at VARCHAR, batch BIGINT, line BIGINT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS _sl_batches (batch BIGINT, source VARCHAR, docs BIGINT, "
        "loaded BIGINT, skipped BIGINT)"
    )


__all__ = ["Registry", "Table", "Column", "Change", "decimal_type"]
