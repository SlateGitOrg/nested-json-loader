"""The type lattice that decides which column types may widen into which.

Elements: NULL, BOOL, BIGINT, DECIMAL(p,s), VARCHAR and the containers OBJECT and ARRAY, plus
CONFLICT as the absorbing top element. ``join`` follows only lossless widening edges:

* NULL to anything
* BIGINT to DECIMAL
* DECIMAL to a wider DECIMAL (integer digits = max, scale = max, precision capped at 38)

Every other pair of distinct types is a conflict, and the loader answers a conflict by writing
the value to a variant column instead of coercing it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

MAX_PRECISION = 38
BIGINT_DIGITS = 19
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


@dataclass(frozen=True)
class Type:
    kind: str
    precision: int = 0
    scale: int = 0

    def __str__(self) -> str:
        if self.kind == "DECIMAL":
            return f"DECIMAL({self.precision},{self.scale})"
        return self.kind

    @property
    def is_numeric(self) -> bool:
        return self.kind in ("BIGINT", "DECIMAL")


NULL = Type("NULL")
BOOL = Type("BOOL")
BIGINT = Type("BIGINT")
VARCHAR = Type("VARCHAR")
OBJECT = Type("OBJECT")
ARRAY = Type("ARRAY")
CONFLICT = Type("CONFLICT")


def decimal_type(precision: int, scale: int) -> Type:
    if not (1 <= precision <= MAX_PRECISION and 0 <= scale <= precision):
        raise ValueError(f"invalid DECIMAL({precision},{scale})")
    return Type("DECIMAL", precision, scale)


def int_digits(t: Type) -> int:
    """Digits left of the decimal point that a numeric type can hold."""
    if t.kind == "BIGINT":
        return BIGINT_DIGITS
    return t.precision - t.scale


def scale_of(t: Type) -> int:
    return t.scale if t.kind == "DECIMAL" else 0


def join(a: Type, b: Type) -> Type:
    """Least upper bound of two types along lossless edges; CONFLICT otherwise."""
    if a == b:
        return a
    if a == CONFLICT or b == CONFLICT:
        return CONFLICT
    if a == NULL:
        return b
    if b == NULL:
        return a
    if a.is_numeric and b.is_numeric:
        i = max(int_digits(a), int_digits(b))
        s = max(scale_of(a), scale_of(b))
        return decimal_type(min(MAX_PRECISION, i + s), s)
    return CONFLICT


def join_exact(a: Type, b: Type) -> Type:
    """Like ``join`` but a result that needed the 38-digit cap is a conflict.

    The loader uses this one: a column is only widened when every existing value still fits.
    """
    j = join(a, b)
    if j.kind == "DECIMAL" and a.is_numeric and b.is_numeric:
        if max(int_digits(a), int_digits(b)) + max(scale_of(a), scale_of(b)) > MAX_PRECISION:
            return CONFLICT
    return j


def decimal_shape(value: int | Decimal) -> tuple[int, int]:
    """(integer digits, scale) needed to hold a number exactly."""
    if isinstance(value, int):
        return len(str(abs(value))), 0
    exp = value.as_tuple().exponent
    if not isinstance(exp, int):
        raise ValueError(f"not a finite number: {value}")
    digits = len(value.as_tuple().digits)
    if exp >= 0:
        return digits + exp, 0
    scale = -exp
    return max(digits - scale, 0), scale


def normalise_number(value: int | Decimal) -> int | Decimal:
    """Integral decimals become ints so that 1E+2, 100 and 100.0-with-scale-0 agree."""
    if isinstance(value, Decimal) and value.is_finite():
        if value.as_tuple().exponent >= 0:  # type: ignore[operator]
            return int(value)
    return value


def infer_type(value: object) -> Type:
    """Lattice type of one parsed JSON value; CONFLICT for numbers beyond DECIMAL(38)."""
    if value is None:
        return NULL
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, dict):
        return OBJECT
    if isinstance(value, list):
        return ARRAY
    if isinstance(value, str):
        return VARCHAR
    if isinstance(value, float):
        value = Decimal(repr(value))
    if isinstance(value, (int, Decimal)):
        value = normalise_number(value)
        if isinstance(value, int) and INT64_MIN <= value <= INT64_MAX:
            return BIGINT
        ints, scale = decimal_shape(value)
        precision = max(ints + scale, 1)
        if precision > MAX_PRECISION:
            return CONFLICT
        return decimal_type(precision, scale)
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def value_fits(t: Type, value: object) -> bool:
    """Whether ``value`` can be stored in a column of type ``t`` without any loss."""
    vt = infer_type(value)
    if t.kind in ("BOOL", "VARCHAR", "BIGINT"):
        return vt == t
    if t.kind == "DECIMAL" and vt.is_numeric:
        ints, scale = decimal_shape(normalise_number(value))  # type: ignore[arg-type]
        return ints <= int_digits(t) and scale <= t.scale
    return False


def duckdb_type(t: Type) -> str:
    return {"BOOL": "BOOLEAN"}.get(t.kind) or str(t)


def parse_type(name: str) -> Type:
    name = name.strip().upper()
    if name.startswith("DECIMAL("):
        p, s = name[len("DECIMAL(") : -1].split(",")
        return decimal_type(int(p), int(s))
    return {"BOOLEAN": BOOL}.get(name) or Type(name)
