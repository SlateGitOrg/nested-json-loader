"""The three synthetic API versions loaded end to end."""

from decimal import Decimal

import duckdb

from nested_json_loader import synth
from nested_json_loader.canonical import canonicalise
from nested_json_loader.schema import Registry, quote

from .conftest import checksums, load, rebuilt


def history(con, batch=None):
    rows = con.execute(
        "SELECT batch, change, table_name, column_name, detail FROM _sl_schema_history ORDER BY seq"
    ).fetchall()
    return [r for r in rows if batch is None or r[0] == batch]


def test_generator_is_deterministic_and_seed_sensitive():
    a, b, c = synth.generate(11), synth.generate(11), synth.generate(12)
    assert a.batches == b.batches
    assert a.batches != c.batches


def test_batch_sizes_and_resends(synthetic):
    assert [len(b) for b in synthetic.batches] == [250, 200, 193]
    assert len(synthetic.newer_ids) == 40 and len(synthetic.stale_ids) == 3
    assert len(synthetic.na_order_ids) == 2


def test_v2_prices_are_strings_with_exactly_two_na(synthetic):
    prices = [li["price"] for o in synthetic.batches[1] for li in o["line_items"]]
    assert all(isinstance(p, str) for p in prices)
    assert prices.count("N/A") == 2
    assert all(
        isinstance(li["price"], Decimal) for o in synthetic.batches[0] for li in o["line_items"]
    )


def test_post_creation_schema_changes_are_exactly_the_documented_ones(loaded):
    con, _ = loaded
    post = [r for r in history(con) if r[1] != "table_added" or r[0] > 1]
    assert [(r[0], r[1], r[2], r[3]) for r in post if r[1] != "table_added"] == [
        (2, "variant_added", "orders__line_items", "price__v_text"),
        (3, "variant_added", "orders", "shipping_address__v_text"),
        (3, "widened", "orders", "total_weight_grams"),
    ]
    assert sorted(r[2] for r in post if r[1] == "table_added") == [
        "orders__refunds",
        "orders__refunds__refund_line_items",
    ]
    assert {r[0] for r in post if r[1] == "table_added"} == {3}
    widened = next(r for r in post if r[1] == "widened")
    assert widened[4] == "BIGINT -> DECIMAL(20,1)"


def test_note_attribute_variants_exist_from_batch_one(loaded):
    con, _ = loaded
    added = {r[1] for r in history(con, 1) if r[2] == "orders__note_attributes"}
    assert added == {"table_added"}  # variants are created with the table
    table = next(
        t
        for t in Registry.load(con, "orders").tables.values()
        if t.name == "orders__note_attributes"
    )
    cols = table.columns
    assert str(cols["value"].type) == "BOOL"
    assert {"value__v_bigint", "value__v_decimal", "value__v_text"} <= set(cols)
    assert {"value__unit", "value__amount"} <= set(cols)  # the object values flatten


def test_resends_replace_subtrees_without_orphans(loaded, synthetic):
    con, results = loaded
    assert results[2].skipped == 3 and results[2].replaced == 40
    roots = "SELECT _sl_id FROM orders"
    registry = Registry.load(con, "orders")
    checked = 0
    for table in registry.tables.values():
        parent = registry.parent_of(table)
        if parent is None:
            continue
        orphans = con.execute(
            f"SELECT count(*) FROM {quote(table.name)} c WHERE NOT EXISTS "
            f"(SELECT 1 FROM {quote(parent.name)} p WHERE p._sl_id = c._sl_parent_id)"
        ).fetchone()[0]
        assert orphans == 0, table.name
        checked += 1
    assert checked >= 4
    assert con.execute(f"SELECT count(*) FROM ({roots})").fetchone()[0] == 600


def test_newer_versions_win_and_stale_ones_are_ignored(loaded, synthetic):
    con, _ = loaded
    newest = synth.latest_documents(synthetic.batches)
    for oid in synthetic.newer_ids[:5] + synthetic.stale_ids:
        assert rebuilt(con, oid)["status"] == newest[oid]["status"]
        assert rebuilt(con, oid)["status"] != "stale"
    for oid in synthetic.newer_ids:
        assert len(rebuilt(con, oid)["line_items"]) == len(newest[oid]["line_items"])


def test_every_latest_order_rebuilds_to_its_source(loaded, synthetic):
    con, _ = loaded
    for oid, doc in synth.latest_documents(synthetic.batches).items():
        assert canonicalise(rebuilt(con, oid)) == canonicalise(doc), oid


def test_loading_a_batch_twice_changes_no_table(synthetic):
    con = duckdb.connect()
    for batch in synthetic.batches:
        load(con, batch)
    before = checksums(con)
    again = load(con, synthetic.batches[2])
    assert checksums(con) == before
    assert again.changes == [] and again.loaded == again.docs - again.skipped


def test_reloading_the_first_batch_is_a_no_op(synthetic):
    con = duckdb.connect()
    load(con, synthetic.batches[0])
    before = checksums(con)
    result = load(con, synthetic.batches[0])
    assert checksums(con) == before
    assert result.changes == []


def test_ties_on_updated_at_go_to_the_later_line():
    con = duckdb.connect()
    load(
        con,
        [{"id": 1, "updated_at": "5", "s": "first"}, {"id": 1, "updated_at": "5", "s": "second"}],
    )
    assert rebuilt(con, 1)["s"] == "second"
