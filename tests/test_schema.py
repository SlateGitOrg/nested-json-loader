from decimal import Decimal

import duckdb

from nested_json_loader.schema import Registry

from .conftest import load, rebuilt


def history(con):
    return con.execute(
        "SELECT batch, change, table_name, column_name FROM _sl_schema_history ORDER BY seq"
    ).fetchall()


def column_type(con, table, column):
    rows = con.execute(f"DESCRIBE {table}").fetchall()
    return {r[0]: r[1] for r in rows}[column]


def test_bigint_widens_to_decimal_with_one_history_entry():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "w": 5}])
    result = load(con, [{"id": 2, "updated_at": "1", "w": Decimal("1250.5")}])
    assert column_type(con, "orders", "w") == "DECIMAL(20,1)"
    assert [(c.kind, c.table, c.column) for c in result.changes] == [("widened", "orders", "w")]
    assert result.changes[0].detail == "BIGINT -> DECIMAL(20,1)"
    assert rebuilt(con, 1)["w"] == 5 and rebuilt(con, 2)["w"] == Decimal("1250.5")


def test_narrowing_never_happens():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "p": Decimal("1.50")}])
    before = history(con)
    result = load(con, [{"id": 2, "updated_at": "1", "p": 5}])
    assert column_type(con, "orders", "p") == "DECIMAL(3,2)"
    assert result.changes == []
    assert history(con) == before
    assert rebuilt(con, 2)["p"] == 5


def test_a_wider_integer_widens_the_decimal_column_once():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "p": Decimal("1.50")}])
    result = load(con, [{"id": 2, "updated_at": "1", "p": 12345}])
    assert column_type(con, "orders", "p") == "DECIMAL(21,2)"
    assert [c.kind for c in result.changes] == ["widened"]


def test_conflicting_values_go_to_typed_variant_columns():
    con = duckdb.connect()
    docs = [
        {"id": 1, "updated_at": "1", "v": 5, "w": "text"},
        {"id": 2, "updated_at": "1", "v": "five", "w": 7},
        {"id": 3, "updated_at": "1", "v": True, "w": False},
        {"id": 4, "updated_at": "1", "v": 10**40, "w": 2**70},
        {"id": 5, "updated_at": "1", "v": Decimal("1.5"), "w": Decimal("2.5")},
    ]
    load(con, docs)
    assert column_type(con, "orders", "v") == "DECIMAL(20,1)"  # 5 and 1.5 widen along the lattice
    assert column_type(con, "orders", "v__v_text") == "VARCHAR"
    assert column_type(con, "orders", "v__v_bool") == "BOOLEAN"
    assert column_type(con, "orders", "v__v_json") == "VARCHAR"  # 41 digits fit no DECIMAL
    assert column_type(con, "orders", "w") == "VARCHAR"
    assert column_type(con, "orders", "w__v_bigint") == "BIGINT"
    assert column_type(con, "orders", "w__v_bool") == "BOOLEAN"
    assert column_type(con, "orders", "w__v_decimal") == "DECIMAL(23,1)"
    for doc in docs:
        assert rebuilt(con, doc["id"]) == doc


def test_variant_columns_added_after_creation_are_logged_as_variant_added():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "v": 5}])
    result = load(con, [{"id": 2, "updated_at": "1", "v": "x"}])
    assert [(c.kind, c.column) for c in result.changes] == [("variant_added", "v__v_text")]


def test_scalar_where_an_object_was_flattened_goes_to_an_object_variant():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "addr": {"city": "Lyon"}}])
    result = load(con, [{"id": 2, "updated_at": "1", "addr": "PICKUP"}])
    assert [(c.kind, c.column) for c in result.changes] == [("variant_added", "addr__v_text")]
    assert rebuilt(con, 1)["addr"] == {"city": "Lyon"}
    assert rebuilt(con, 2)["addr"] == "PICKUP"


def test_case_colliding_keys_get_distinct_columns_and_a_recorded_rename():
    con = duckdb.connect()
    doc = {"id": 1, "updated_at": "1", "Total": 1, "total": 2}
    result = load(con, [doc])
    names = [r[0] for r in con.execute("DESCRIBE orders").fetchall()]
    assert "Total" in names
    renamed = [n for n in names if n.startswith("total_")]
    assert len(renamed) == 1
    assert [(c.kind, c.table) for c in result.changes if c.kind == "renamed"] == [
        ("renamed", "orders")
    ]
    assert rebuilt(con, 1) == doc


def test_reserved_and_dunder_keys_survive():
    con = duckdb.connect()
    doc = {"id": 1, "updated_at": "1", "_sl_id": "x", "a__b": 1, "a": {"b": 2}}
    load(con, [doc])
    assert rebuilt(con, 1) == doc


def test_registry_survives_a_reload_from_the_database():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "a": [{"b": 1}], "c": {"d": "x"}}])
    reg = Registry.load(con, "orders")
    assert [t.name for t in reg.tables.values()] == ["orders", "orders__a"]
    assert reg.tables[()].leaf(("c", "d"), "base").name == "c__d"
    assert not reg.dirty


def test_history_records_new_tables_once_and_not_their_columns():
    con = duckdb.connect()
    load(con, [{"id": 1, "updated_at": "1", "a": [{"b": 1}]}])
    assert history(con) == [
        (1, "table_added", "orders", None),
        (1, "table_added", "orders__a", None),
    ]
