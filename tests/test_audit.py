"""Fan-out: the audit passes the shredded tables and fails the naive flattener."""

from decimal import Decimal

import duckdb

from nested_json_loader import audit, jsonio, synth
from nested_json_loader.baseline import flatten, naive_leaf_sums
from nested_json_loader.schema import Registry
from nested_json_loader.views import create_views

from .conftest import FIXTURES, load


def fixture_docs():
    return [d for _, d in jsonio.read_jsonl(FIXTURES / "fan_out.jsonl")]


def prepared():
    con = duckdb.connect()
    docs = fixture_docs()
    load(con, docs)
    registry = Registry.load(con, "orders")
    create_views(con, registry)
    return con, registry, docs


def test_true_revenue_is_27_50_and_naive_flattening_reports_47_50():
    con, registry, docs = prepared()
    args = ("line_items", "price", "quantity")
    assert audit.revenue_raw(docs, *args) == Decimal("27.50")
    assert audit.revenue_tables(con, registry, *args) == Decimal("27.50")
    assert audit.revenue_naive(docs, *args) == Decimal("47.50")


def test_naive_flatten_cross_joins_sibling_arrays():
    order_a, order_b = fixture_docs()
    assert len(flatten(order_a)) == 4  # 2 lines x 2 fulfillments
    assert len(flatten(order_b)) == 1


def test_audit_passes_for_the_tables():
    con, registry, docs = prepared()
    report = audit.audit(con, registry, docs)
    assert report.ok
    assert {a.path: (a.rows, a.length_sum, a.raw) for a in report.arrays}[
        "fulfillments.tracking_numbers"
    ] == (2, 2, 2)


def test_audit_fails_for_the_baseline():
    _, _, docs = prepared()
    raw, _ = audit.raw_stats(docs)
    naive, rows = naive_leaf_sums(docs)
    assert rows == 5
    checks = {c.path: c for c in audit.leaf_checks(raw, naive)}
    assert not checks["line_items.price"].ok
    assert checks["line_items.price"].raw == Decimal("22.50")
    assert checks["line_items.price"].other == Decimal("37.50")


def test_audit_detects_a_tampered_table():
    con, registry, docs = prepared()
    con.execute("DELETE FROM orders__line_items WHERE _sl_idx = 1")
    report = audit.audit(con, registry, docs)
    assert not report.ok
    bad = [a.path for a in report.arrays if not a.ok]
    assert bad == ["line_items"]


def test_audit_ties_every_leaf_on_the_synthetic_data(loaded, synthetic):
    con, _ = loaded
    registry = Registry.load(con, "orders")
    docs = list(synth.latest_documents(synthetic.batches).values())
    report = audit.audit(con, registry, docs)
    assert report.ok
    assert len(report.arrays) == 7


def test_latest_documents_keeps_the_newest_version_per_key():
    docs = [
        {"id": 1, "updated_at": "2", "v": "b"},
        {"id": 1, "updated_at": "1", "v": "old"},
        {"id": 2, "updated_at": "1", "v": "x"},
    ]
    latest = audit.latest_documents(docs, "id", "updated_at")
    assert [d["v"] for d in latest] == ["b", "x"]


def _revenue(docs):
    con = duckdb.connect()
    load(con, docs)
    registry = Registry.load(con, "orders")
    args = ("line_items", "price", "quantity")
    return audit.revenue_raw(docs, *args), audit.revenue_tables(con, registry, *args)


def test_revenue_reads_text_prices_when_the_first_batch_made_the_column_text():
    def order(i, price, qty=2):
        return {"id": i, "updated_at": "t", "line_items": [{"price": price, "quantity": qty}]}

    docs = [order(1, "19.99"), order(2, "N/A"), order(3, 5), order(4, Decimal("2.50"), 4)]
    con = duckdb.connect()
    load(con, docs[:1])
    load(con, docs[1:])
    registry = Registry.load(con, "orders")
    args = ("line_items", "price", "quantity")
    assert registry.by_display("line_items").leaf(("price",), "base").type.kind == "VARCHAR"
    assert audit.revenue_tables(con, registry, *args) == Decimal("59.98")
    assert audit.revenue_raw(docs, *args) == Decimal("59.98")


def test_revenue_ignores_array_elements_that_are_not_objects():
    docs = [{"id": 1, "updated_at": "t", "line_items": [3, "x", None, {"price": 2, "quantity": 5}]}]
    raw, tables = _revenue(docs)
    assert raw == tables == Decimal(10)
