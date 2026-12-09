from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from nested_json_loader.types import (
    ARRAY,
    BIGINT,
    BOOL,
    CONFLICT,
    NULL,
    OBJECT,
    VARCHAR,
    decimal_type,
    duckdb_type,
    infer_type,
    join,
    join_exact,
    normalise_number,
    parse_type,
    value_fits,
)

D = decimal_type


def _decimal(scale: int, int_digits: int):
    int_digits = min(int_digits, 38 - scale)
    return D((int_digits + scale) or 1, scale)


# Scales and integer parts up to 30 each, so a join of two types can need more than 38 digits and
# reach the cap.
decimals = st.builds(_decimal, st.integers(0, 30), st.integers(0, 30))
types = st.one_of(st.sampled_from([NULL, BOOL, BIGINT, VARCHAR, OBJECT, ARRAY, CONFLICT]), decimals)


def test_bigint_joins_decimal_to_widest_integer_part():
    assert join(BIGINT, D(5, 2)) == D(21, 2)


def test_decimals_join_by_integer_digits_and_scale():
    assert join(D(6, 1), D(5, 3)) == D(8, 3)


def test_null_joins_to_anything():
    for t in (BOOL, BIGINT, VARCHAR, D(5, 2), OBJECT, ARRAY):
        assert join(NULL, t) == t
        assert join(t, NULL) == t


def test_other_pairs_are_conflicts():
    assert join(BOOL, BIGINT) == CONFLICT
    assert join(OBJECT, VARCHAR) == CONFLICT
    assert join(ARRAY, OBJECT) == CONFLICT
    assert join(VARCHAR, D(5, 2)) == CONFLICT
    assert join(BOOL, D(5, 2)) == CONFLICT


def test_precision_is_capped_at_38_and_exact_join_refuses_it():
    assert join(D(38, 0), D(5, 5)) == D(38, 5)
    assert join_exact(D(38, 0), D(5, 5)) == CONFLICT
    assert join_exact(D(30, 0), D(5, 5)) == D(35, 5)


@given(types, types)
def test_join_is_commutative(a, b):
    assert join(a, b) == join(b, a)


@given(types, types, types)
def test_join_is_associative(a, b, c):
    assert join(join(a, b), c) == join(a, join(b, c))


@given(types)
def test_join_is_idempotent(a):
    assert join(a, a) == a


@given(types)
def test_join_never_narrows_a_numeric_type(a):
    j = join(a, BIGINT)
    if a.kind == "DECIMAL":
        assert j.kind == "DECIMAL" and j.scale == a.scale and j.precision >= a.precision


def test_infer_type_of_json_values():
    assert infer_type(None) == NULL
    assert infer_type(True) == BOOL
    assert infer_type(7) == BIGINT
    assert infer_type(Decimal("19.99")) == D(4, 2)
    assert infer_type(Decimal("0.001")) == D(3, 3)
    assert infer_type("x") == VARCHAR
    assert infer_type({}) == OBJECT
    assert infer_type([]) == ARRAY
    assert infer_type(2**70) == D(22, 0)
    assert infer_type(10**45) == CONFLICT


def test_integral_decimals_normalise_to_integers():
    assert normalise_number(Decimal("1E+2")) == 100
    assert isinstance(normalise_number(Decimal("5")), int)
    assert infer_type(Decimal("1E+2")) == BIGINT


def test_value_fits_never_narrows_a_decimal_column():
    assert value_fits(D(5, 2), 7)
    assert value_fits(D(5, 2), Decimal("123.4"))
    assert not value_fits(D(5, 2), 1234)
    assert not value_fits(D(5, 2), Decimal("1.234"))
    assert not value_fits(BIGINT, Decimal("1.5"))
    assert not value_fits(VARCHAR, 5)


def test_type_names_round_trip():
    for t in (BOOL, BIGINT, VARCHAR, D(21, 2)):
        assert parse_type(duckdb_type(t)) == t


@given(decimals, decimals)
def test_join_caps_precision_at_38_for_generated_decimals(a, b):
    j = join(a, b)
    needed = max(a.precision - a.scale, b.precision - b.scale) + max(a.scale, b.scale)
    assert j.precision == min(38, needed)
    assert (join_exact(a, b) == CONFLICT) == (needed > 38)
