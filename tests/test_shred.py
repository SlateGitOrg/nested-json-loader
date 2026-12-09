from collections import Counter
from decimal import Decimal

import duckdb

from nested_json_loader import jsonio
from nested_json_loader.schema import Registry, quote
from nested_json_loader.shred import child_id, key_text, root_id_for, shred_document

from .conftest import FIXTURES, load


def fixture_docs():
    return [d for _, d in jsonio.read_jsonl(FIXTURES / "fan_out.jsonl")]


def test_fixture_shreds_to_exact_row_counts():
    con = duckdb.connect()
    load(con, fixture_docs())
    counts = {
        t.name: con.execute(f"SELECT count(*) FROM {quote(t.name)}").fetchone()[0]
        for t in Registry.load(con, "orders").tables.values()
    }
    assert counts == {
        "orders": 2,
        "orders__line_items": 3,
        "orders__fulfillments": 2,
        "orders__fulfillments__tracking_numbers": 2,
    }


def test_ids_are_pinned_sha256_prefixes():
    # sha256("1")[:16] for the root, then sha256(parent \x1f path \x1f index)[:16]
    assert root_id_for(1) == "6b86b273ff34fce1"
    first_line = child_id("6b86b273ff34fce1", (("line_items",),), 0)
    assert first_line == "38af06fe17f4ec22"
    rows = shred_document(fixture_docs()[0], 1)
    assert [r.id for r in rows if r.table == (("line_items",),)][0] == first_line


def test_rows_carry_parent_root_and_index():
    rows = shred_document(fixture_docs()[0], 1)
    root = rows[0]
    assert root.parent_id is None and root.idx is None and root.root_id == root.id
    lines = [r for r in rows if r.table == (("line_items",),)]
    assert [r.idx for r in lines] == [0, 1]
    assert {r.parent_id for r in lines} == {root.id} and {r.root_id for r in lines} == {root.id}
    tracking = [r for r in rows if r.table == (("fulfillments",), ("tracking_numbers",))]
    assert len(tracking) == 2 and all(r.parent_id != root.id for r in tracking)


def test_parents_are_emitted_before_children():
    rows = shred_document(fixture_docs()[0], 1)
    seen = set()
    for r in rows:
        assert r.parent_id is None or r.parent_id in seen
        seen.add(r.id)


def test_scalar_arrays_use_a_value_column_and_length_column():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "t", "tags": ["a", "b"]}])
    cols = [r[0] for r in con.execute("DESCRIBE orders__tags").fetchall()]
    assert cols == ["_sl_id", "_sl_parent_id", "_sl_root_id", "_sl_idx", "value"]
    assert con.execute("SELECT value FROM orders__tags ORDER BY _sl_idx").fetchall() == [
        ("a",),
        ("b",),
    ]
    assert con.execute("SELECT tags__n FROM orders").fetchall() == [(2,)]


def test_empty_array_and_missing_key_stay_distinct():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "t", "tags": []}, {"id": 2, "updated_at": "t"}])
    assert con.execute("SELECT id, tags__n FROM orders ORDER BY id").fetchall() == [
        (1, 0),
        (2, None),
    ]


def test_objects_flatten_with_double_underscore():
    con = duckdb.connect()
    load(
        con,
        [{"id": 1, "updated_at": "t", "ship": {"city": "Lyon", "geo": {"lat": Decimal("1.5")}}}],
    )
    cols = {r[0] for r in con.execute("DESCRIBE orders").fetchall()}
    assert {"ship__city", "ship__geo__lat"} <= cols


def test_row_counts_follow_the_documents_arrays():
    rows = shred_document({"id": 1, "a": [1, 2, 3], "b": [{"c": [1, 2]}, {"c": []}], "d": []}, 1)
    assert Counter(r.table for r in rows) == {
        (): 1,
        (("a",),): 3,
        (("b",),): 2,
        (("b",), ("c",)): 2,
    }


def test_an_integer_key_and_its_string_form_are_the_same_root():
    assert key_text(1) == key_text("1")
    assert root_id_for(1) == root_id_for("1")
