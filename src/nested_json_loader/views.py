"""`<table>_typed` views: strings that parse as the column's type become real values again.

When a column was widened around a text variant (for example ``price`` DECIMAL plus
``price__v_text`` holding "19.99"), the view returns ``COALESCE(price, <exact cast of the text>)``
and flags rows whose text could not be cast in ``_sl_uncastable__<column>``.

DuckDB's ``TRY_CAST`` rounds and reinterprets (``'19.999'`` to DECIMAL(5,2) gives 20.00, ``'1.5'``
to BIGINT gives 2, ``'0x10'`` to BIGINT gives 16), so a cast is accepted only when the text has
the exact shape of a value of the target type that survives the cast unchanged.
"""

from __future__ import annotations

import duckdb

from .schema import SYS_COLUMNS, Registry, Table, quote
from .types import duckdb_type

UNCASTABLE_PREFIX = "_sl_uncastable__"


def view_name(table_name: str) -> str:
    return f"{table_name}_typed"


def _castable(table: Table) -> list[tuple[str, str, str]]:
    """(base column, text variant column, DuckDB type) for every castable pair."""
    out = []
    for col in table.columns.values():
        if col.kind != "leaf" or col.role != "base" or col.type.kind == "VARCHAR":
            continue
        text = table.leaf(col.path, "text")
        if text is not None:
            out.append((col.name, text.name, duckdb_type(col.type)))
    return out


def _exact_cast(text: str, ty: str) -> str:
    """A cast expression that is NULL unless the text is exactly representable in ``ty``."""
    if ty == "BIGINT":
        shape = "^-?[0-9]+$"
    elif ty == "BOOLEAN":
        shape = "^(true|false)$"
    elif ty.startswith("DECIMAL("):
        scale = int(ty[len("DECIMAL(") : -1].split(",")[1])
        frac = f"(\\.[0-9]{{1,{scale}}}0*)?" if scale else "(\\.0+)?"
        shape = f"^-?[0-9]+{frac}$"
    else:
        shape = "^$"
    return (
        f"CASE WHEN regexp_matches({quote(text)}, '{shape}') "
        f"THEN TRY_CAST({quote(text)} AS {ty}) END"
    )


def drop_views(con: duckdb.DuckDBPyConnection, registry: Registry) -> None:
    for t in registry.tables.values():
        con.execute(f"DROP VIEW IF EXISTS {quote(view_name(t.name))}")


def create_views(con: duckdb.DuckDBPyConnection, registry: Registry) -> None:
    for table in registry.tables.values():
        castable = {base: (text, ty) for base, text, ty in _castable(table)}
        select = [quote(n) for n, _ in SYS_COLUMNS]
        flags = []
        for col in table.columns.values():
            if col.name in castable:
                text, ty = castable[col.name]
                cast = _exact_cast(text, ty)
                select.append(f"COALESCE({quote(col.name)}, {cast}) AS {quote(col.name)}")
                flag = quote(UNCASTABLE_PREFIX + col.name)
                flags.append(f"({quote(text)} IS NOT NULL AND {cast} IS NULL) AS {flag}")
            else:
                select.append(quote(col.name))
        body = ", ".join(select + flags)
        con.execute(
            f"CREATE OR REPLACE VIEW {quote(view_name(table.name))} AS "
            f"SELECT {body} FROM {quote(table.name)}"
        )


def uncastable_counts(
    con: duckdb.DuckDBPyConnection, registry: Registry
) -> list[tuple[str, str, int]]:
    """(table, column, rows whose text variant could not be cast), in schema order."""
    out = []
    for table in registry.tables.values():
        for base, _, _ in _castable(table):
            flag = quote(UNCASTABLE_PREFIX + base)
            n = con.execute(
                f"SELECT count(*) FROM {quote(view_name(table.name))} WHERE {flag}"
            ).fetchone()[0]
            out.append((table.name, base, int(n)))
    return out
