from decimal import Decimal

import duckdb
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nested_json_loader.canonical import canonicalise

from .conftest import load, rebuilt

KEYS = st.sampled_from(["a", "b", "A", "total", "Total", "x__y", "value", "n", "_sl_id", "k k"])
TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), max_size=6
)
SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(10**6), 10**6),
    st.integers(-(10**25), 10**25),
    st.integers(10**40, 10**41),
    st.decimals(min_value=-(10**9), max_value=10**9, places=2),
    st.decimals(min_value=-1, max_value=1, places=5),
    TEXT,
)


def tree(depth):
    if depth == 0:
        return SCALARS
    sub = tree(depth - 1)
    return st.one_of(SCALARS, st.lists(sub, max_size=4), st.dictionaries(KEYS, sub, max_size=3))


DOCUMENT = st.dictionaries(KEYS, tree(3), max_size=4)

SETTINGS = settings(
    max_examples=80,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


@SETTINGS
@given(st.lists(DOCUMENT, min_size=1, max_size=4))
def test_documents_rebuild_equal_after_canonicalisation(bodies):
    docs = [{**body, "id": i, "updated_at": "t"} for i, body in enumerate(bodies, 1)]
    con = duckdb.connect()
    load(con, docs)
    for doc in docs:
        assert canonicalise(rebuilt(con, doc["id"])) == canonicalise(doc)


@settings(SETTINGS, max_examples=25)
@given(st.lists(DOCUMENT, min_size=2, max_size=4))
def test_the_same_holds_when_batches_arrive_separately(bodies):
    docs = [{**body, "id": i, "updated_at": "t"} for i, body in enumerate(bodies, 1)]
    con = duckdb.connect()
    for doc in docs:
        load(con, [doc])
    for doc in docs:
        assert canonicalise(rebuilt(con, doc["id"])) == canonicalise(doc)


def test_canonicalisation_rules():
    assert canonicalise({"a": None, "b": 1}) == canonicalise({"b": Decimal("1.0")})
    assert canonicalise({"x": 1, "y": 2}) == canonicalise({"y": 2, "x": 1})
    assert canonicalise(True) != canonicalise(1)
    assert canonicalise({"a": {}}) != canonicalise({})
    assert canonicalise([None]) != canonicalise([])


def test_hand_picked_awkward_documents_round_trip():
    docs = [
        {"id": 1, "updated_at": "t", "e": {}, "n": {"x": None}, "l": [None, {}, [], [[1], []]]},
        {"id": 2, "updated_at": "t", "l": [1, {"value": 2}, "s", [3, 4], True], "value": [5]},
        {"id": 3, "updated_at": "t", "a": {"b": {"c": [{"d": Decimal("0.001")}]}}, "a__b": 1},
        {"id": 4, "updated_at": "t", "Total": 1, "total": 2, "TOTAL": 3},
    ]
    con = duckdb.connect()
    load(con, docs)
    for doc in docs:
        assert canonicalise(rebuilt(con, doc["id"])) == canonicalise(doc)
