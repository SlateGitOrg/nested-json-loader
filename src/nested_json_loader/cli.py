"""Command line interface: load, schema, rebuild, audit, synth."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated

import duckdb
import typer

from . import audit as audit_mod
from . import jsonio
from . import synth as synth_mod
from .baseline import naive_leaf_sums
from .load import LoadError, LoadResult, load_file
from .rebuild import rebuild_document
from .schema import Registry
from .views import uncastable_counts

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

DbOption = Annotated[Path, typer.Option("--db", help="DuckDB database file.")]


def _open_existing(db: Path) -> duckdb.DuckDBPyConnection:
    if not db.exists():
        typer.echo(f"error: {db} does not exist; run `nested-json-loader load` first", err=True)
        raise typer.Exit(2)
    return duckdb.connect(str(db))


def _meta(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    return dict(con.execute("SELECT name, value FROM _sl_meta").fetchall())


def format_load(result: LoadResult, source: str) -> str:
    lines = [
        f"batch {result.batch}  {source}: {result.docs} documents, {result.loaded} loaded "
        f"({result.replaced} replaced earlier versions), {result.skipped} skipped as older",
        "rows per table:",
    ]
    width = max(len(t) for t in result.rows)
    lines += [f"  {name.ljust(width)}  {n:>6}" for name, n in result.rows.items()]
    lines.append("schema changes:" if result.changes else "schema changes: none")
    for c in result.changes:
        target = f"{c.table}.{c.column}" if c.column else c.table
        detail = f"  ({c.detail})" if c.detail else ""
        lines.append(f"  {c.kind.ljust(13)} {target}{detail}")
    return "\n".join(lines)


@app.command()
def load(
    payloads: Annotated[Path, typer.Argument(help="JSON Lines file, one root document per line.")],
    db: DbOption,
    root: Annotated[str, typer.Option(help="Name of the root table.")] = "orders",
    key: Annotated[str, typer.Option(help="Root key field (dotted path allowed).")] = "id",
    updated_at: Annotated[
        str | None, typer.Option("--updated-at", help="Field that orders versions of a root.")
    ] = None,
) -> None:
    """Load one batch of documents."""
    con = duckdb.connect(str(db))
    try:
        result = load_file(con, payloads, root=root, key=key, updated_at=updated_at)
    except LoadError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(format_load(result, payloads.name))
    registry = Registry.load(con, root)
    for table, column, n in uncastable_counts(con, registry):
        typer.echo(f"uncastable text in {table}.{column}: {n}")


@app.command()
def schema(db: DbOption) -> None:
    """Show the current schema and its change history."""
    con = _open_existing(db)
    registry = Registry.load(con, _meta(con)["root"])
    typer.echo("tables:")
    for table in registry.tables.values():
        typer.echo(f"  {table.name}")
        for col in table.columns.values():
            typer.echo(f"    {col.name.ljust(32)} {col.type}")
    typer.echo("history:")
    rows = con.execute(
        "SELECT batch, change, table_name, column_name, detail FROM _sl_schema_history ORDER BY seq"
    ).fetchall()
    for batch, change, table, column, detail in rows:
        target = f"{table}.{column}" if column else table
        typer.echo(f"  batch {batch}  {change.ljust(13)} {target}  {detail}".rstrip())


@app.command()
def rebuild(
    db: DbOption,
    id: Annotated[str, typer.Option("--id", help="Root key value.")],
) -> None:
    """Print the document stored for one root key."""
    con = _open_existing(db)
    registry = Registry.load(con, _meta(con)["root"])
    try:
        key = jsonio.loads(id)
    except ValueError:
        key = id
    doc = rebuild_document(con, registry, key)
    if doc is None:
        typer.echo(f"error: no document with key {id}", err=True)
        raise typer.Exit(1)
    typer.echo(jsonio.dumps(doc, sort_keys=True))


@app.command()
def audit(
    db: DbOption,
    source: Annotated[
        list[Path], typer.Option("--source", help="The payload files that were loaded.")
    ],
    revenue: Annotated[
        str | None,
        typer.Option(help="ARRAY:PRICE:QUANTITY, e.g. line_items:price:quantity."),
    ] = None,
) -> None:
    """Tie the tables back to the raw payloads (and show what a naive flattener reports)."""
    parts = revenue.split(":") if revenue else []
    if revenue and (len(parts) != 3 or not all(parts)):
        typer.echo(
            f"error: --revenue must be ARRAY:PRICE:QUANTITY, e.g. line_items:price:quantity "
            f"(got {revenue!r})",
            err=True,
        )
        raise typer.Exit(2)
    con = _open_existing(db)
    meta = _meta(con)
    registry = Registry.load(con, meta["root"])
    docs = audit_mod.latest_documents(
        audit_mod.read_sources(source), meta["key"], meta["updated_at"] or None
    )
    report = audit_mod.audit(con, registry, docs)

    typer.echo(f"latest raw documents: {len(docs)}")
    typer.echo("array lengths (child rows = sum of parent __n = raw array elements)")
    for a in report.arrays:
        mark = "ok" if a.ok else "MISMATCH"
        typer.echo(
            f"  {a.path.ljust(38)} rows {a.rows:>6}  sum(__n) {a.length_sum:>6}  "
            f"raw {a.raw:>6}  {mark}"
        )
    typer.echo("numeric leaf sums (raw documents vs tables)")
    for c in report.leaves:
        mark = "ok" if c.ok else "MISMATCH"
        typer.echo(f"  {c.path.ljust(38)} raw {c.raw:>12}  tables {c.other:>12}  {mark}")

    _, naive_rows = naive_leaf_sums(docs)
    typer.echo(f"naive flatten: {naive_rows} rows for {len(docs)} documents")
    if revenue:
        array, price, qty = parts
        raw_rev = audit_mod.revenue_raw(docs, array, price, qty)
        tab_rev = audit_mod.revenue_tables(con, registry, array, price, qty)
        naive_rev = audit_mod.revenue_naive(docs, array, price, qty)
        typer.echo(f"revenue = sum({array}.{price} x {array}.{qty})")
        typer.echo(f"  raw documents       {raw_rev:>14}")
        verdict = "ok" if tab_rev == raw_rev else "MISMATCH"
        typer.echo(f"  nested-json-loader  {tab_rev:>14}  {verdict}")
        factor = naive_rev / raw_rev if raw_rev else Decimal(0)
        typer.echo(
            f"  naive flatten       {naive_rev:>14}  "
            f"{'ok' if naive_rev == raw_rev else f'MISMATCH ({factor:.2f}x)'}"
        )
        report_ok = report.ok and tab_rev == raw_rev
    else:
        report_ok = report.ok
    typer.echo(f"result: {'PASS' if report_ok else 'FAIL'}")
    if not report_ok:
        raise typer.Exit(1)


@app.command()
def synth(
    seed: Annotated[int, typer.Option(help="Generator seed.")] = 11,
    out: Annotated[Path, typer.Option(help="Output directory.")] = Path("out"),
) -> None:
    """Write three API-version payload files and the generator's ground truth."""
    data = synth_mod.generate(seed)
    for path in synth_mod.write_batches(data, out):
        count = len(path.read_text().splitlines()) if path.suffix == ".jsonl" else None
        typer.echo(f"{path}" + (f"  {count} documents" if count is not None else ""))
    extra = len(data.newer_ids), len(data.stale_ids)
    typer.echo(f"re-sends in the last batch: {extra[0]} newer, {extra[1]} stale")
