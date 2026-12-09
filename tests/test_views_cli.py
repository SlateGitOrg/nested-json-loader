"""Typed views and the command line."""

import json
import re
from decimal import Decimal
from pathlib import Path

import duckdb
from typer.testing import CliRunner

from nested_json_loader import synth
from nested_json_loader.cli import app
from nested_json_loader.schema import Registry
from nested_json_loader.views import create_views, uncastable_counts

from .conftest import clean, load

runner = CliRunner()


def test_typed_view_reports_exactly_two_uncastable_prices(loaded, synthetic):
    con, _ = loaded
    registry = Registry.load(con, "orders")
    create_views(con, registry)
    counts = {(t, c): n for t, c, n in uncastable_counts(con, registry)}
    assert counts[("orders__line_items", "price")] == 2


def test_typed_view_revenue_matches_the_generator_to_the_cent(loaded, synthetic):
    con, _ = loaded
    create_views(con, Registry.load(con, "orders"))
    (total,) = con.execute("SELECT sum(price * quantity) FROM orders__line_items_typed").fetchone()
    truth = synth.ground_truth(synthetic.batches)
    assert Decimal(total) == Decimal(truth["revenue"])
    assert truth["uncastable_prices"] == 2


def test_typed_view_casts_text_prices_and_keeps_originals():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "p": Decimal("1.50")}])
    load(con, [{"id": 2, "updated_at": "1", "p": "2.25"}, {"id": 3, "updated_at": "1", "p": "n/a"}])
    create_views(con, Registry.load(con, "orders"))
    rows = con.execute("SELECT id, p, _sl_uncastable__p FROM orders_typed ORDER BY id").fetchall()
    assert rows == [(1, Decimal("1.50"), False), (2, Decimal("2.25"), False), (3, None, True)]


def _typed_p(first, texts):
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "p": first}])
    load(con, [{"id": i + 2, "updated_at": "1", "p": t} for i, t in enumerate(texts)])
    create_views(con, Registry.load(con, "orders"))
    return con.execute(
        "SELECT p, _sl_uncastable__p FROM orders_typed WHERE id > 1 ORDER BY id"
    ).fetchall()


def test_typed_view_never_rounds_decimal_text():
    rows = _typed_p(Decimal("1234.50"), ["19.999", "19.99", "19.990", "0x10", "1e2", "7"])
    assert rows == [
        (None, True),
        (Decimal("19.99"), False),
        (Decimal("19.99"), False),
        (None, True),
        (None, True),
        (Decimal("7.00"), False),
    ]


def test_typed_view_never_rounds_or_reinterprets_text_for_bigint():
    rows = _typed_p(5, ["1.5", "0x10", "42", "-7", "1.0"])
    assert rows == [(None, True), (None, True), (42, False), (-7, False), (None, True)]


def run(*args):
    result = runner.invoke(app, [str(a) for a in args])
    return result.exit_code, clean(result.output)


def test_cli_end_to_end(tmp_path):
    out, db = tmp_path / "out", tmp_path / "w.duckdb"
    code, text = run("synth", "--seed", 11, "--out", out)
    assert code == 0 and "re-sends in the last batch: 40 newer, 3 stale" in text
    files = sorted(out.glob("orders-v*.jsonl"))
    assert [len(f.read_text().splitlines()) for f in files] == [250, 200, 193]
    assert json.loads((out / "truth.json").read_text())["uncastable_prices"] == 2

    for f in files:
        code, text = run(
            "load", f, "--db", db, "--root", "orders", "--key", "id", "--updated-at", "updated_at"
        )
        assert code == 0
    assert "190 loaded (40 replaced earlier versions), 3 skipped as older" in text
    assert "uncastable text in orders__line_items.price: 2" in text

    code, text = run("schema", "--db", db)
    assert code == 0
    assert "batch 3 widened orders.total_weight_grams BIGINT -> DECIMAL(20,1)" in text

    code, text = run("rebuild", "--db", db, "--id", 7)
    assert code == 0 and json.loads(text)["id"] == 7

    source = [a for f in files for a in ("--source", f)]
    code, text = run("audit", "--db", db, *source, "--revenue", "line_items:price:quantity")
    assert code == 0 and "result: PASS" in text
    assert re.search(r"nested-json-loader 1470296\.97 ok", text)
    assert "naive flatten 9052133.62 MISMATCH (6.16x)" in text


def test_cli_rebuild_unknown_id_and_missing_db(tmp_path):
    code, text = run("rebuild", "--db", tmp_path / "none.duckdb", "--id", 1)
    assert code == 2 and "does not exist" in text
    db = tmp_path / "w.duckdb"
    f = tmp_path / "p.jsonl"
    f.write_text('{"id": 1, "updated_at": "1"}\n')
    assert run("load", f, "--db", db, "--updated-at", "updated_at")[0] == 0
    code, text = run("rebuild", "--db", db, "--id", 99)
    assert code == 1 and "no document with key 99" in text


def test_cli_audit_fails_on_naive_revenue_mismatch_only_when_tables_differ(tmp_path):
    db = tmp_path / "w.duckdb"
    f = tmp_path / "fan.jsonl"
    f.write_text((Path(__file__).parent / "fixtures" / "fan_out.jsonl").read_text())
    run("load", f, "--db", db, "--updated-at", "updated_at")
    code, text = run("audit", "--db", db, "--source", f, "--revenue", "line_items:price:quantity")
    assert code == 0
    assert "raw documents 27.50" in text and "naive flatten 47.50" in text


def test_cli_audit_rejects_a_malformed_revenue_spec(tmp_path):
    db = tmp_path / "w.duckdb"
    f = tmp_path / "p.jsonl"
    f.write_text('{"id": 1, "updated_at": "1"}\n')
    run("load", f, "--db", db, "--updated-at", "updated_at")
    for bad in ("line_items", "a:b", "a:b:c:d", "a::c"):
        code, text = run("audit", "--db", db, "--source", f, "--revenue", bad)
        assert code == 2 and "ARRAY:PRICE:QUANTITY" in text
        assert "Traceback" not in text


def test_cli_load_reports_a_nul_in_a_string_as_an_error(tmp_path):
    f = tmp_path / "p.jsonl"
    f.write_text('{"id": 1, "updated_at": "1", "note": "a\\u0000b"}\n')
    code, text = run("load", f, "--db", tmp_path / "w.duckdb", "--updated-at", "updated_at")
    assert code == 1 and "line 1" in text and "NUL" in text
