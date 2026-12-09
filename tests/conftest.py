from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from nested_json_loader import synth
from nested_json_loader.load import LoadResult, load_documents
from nested_json_loader.rebuild import rebuild_document
from nested_json_loader.schema import Registry, quote

FIXTURES = Path(__file__).parent / "fixtures"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean(text: str) -> str:
    """Strip ANSI codes and collapse whitespace so CLI assertions match on any terminal."""
    return re.sub(r"\s+", " ", ANSI.sub("", text)).strip()


def load(
    con: duckdb.DuckDBPyConnection, docs: list[dict[str, Any]], *, stamp: bool = True
) -> LoadResult:
    return load_documents(
        con,
        list(enumerate(docs, 1)),
        root="orders",
        key="id",
        updated_at="updated_at" if stamp else None,
    )


def rebuilt(con: duckdb.DuckDBPyConnection, key: Any) -> Any:
    return rebuild_document(con, Registry.load(con, "orders"), key)


def checksums(con: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Ordered checksum of every data table."""
    out = {}
    for t in Registry.load(con, "orders").tables.values():
        rows = con.execute(f"SELECT * FROM {quote(t.name)} ORDER BY _sl_id, _sl_idx").fetchall()
        out[t.name] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return out


@pytest.fixture(scope="session")
def synthetic():
    return synth.generate(11)


@pytest.fixture(scope="session")
def loaded(synthetic):
    """The three synthetic batches loaded in order; results kept per batch."""
    con = duckdb.connect()
    results = [load(con, batch) for batch in synthetic.batches]
    return con, results
