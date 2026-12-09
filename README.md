# nested-json-loader

[![CI](https://github.com/SlateGitOrg/nested-json-loader/actions/workflows/ci.yml/badge.svg)](https://github.com/SlateGitOrg/nested-json-loader/actions/workflows/ci.yml)

![nested-json-loader](assets/hero.png)

nested-json-loader loads nested API JSON into DuckDB as one parent table plus one child table per array. Column types widen only along lossless edges of a small type lattice, every value that does not fit goes to a typed variant column instead of being coerced, and every source document can be rebuilt exactly from the tables. An audit command ties array lengths and numeric sums in the tables back to the raw payloads, and, given `--revenue`, shows a naive cross-join flattener failing the same revenue check.

## The problem

A marketplace analytics team loads a storefront platform's Orders API (orders containing line items, discount allocations, fulfillments with tracking numbers and note attributes) into a warehouse. `json_normalize`-style flattening cross-joins sibling arrays: an order with two line items and two fulfillments becomes four rows, and revenue is counted twice. Leaving arrays as JSON strings avoids that but nobody can query them.

The payload also drifts between API versions. A price becomes a decimal string, an object becomes a string, a new nested array appears. Naive loaders either crash or coerce the odd values to NULL without saying so. nested-json-loader widens a column only when no stored value can change, diverts the rest to variant columns, and records every schema change in a history table.

All data in this repository is synthetic, produced by a seeded generator (`nested-json-loader synth`).

## How it works

```mermaid
flowchart LR
    A[JSON batches<br/>JSON Lines] --> B[Type inference<br/>against the lattice]
    B --> C[Schema registry<br/>_sl_schema_history]
    C -->|additive DDL only:<br/>ADD COLUMN, widen along a lattice edge,<br/>or a variant column| D[Shredder<br/>parent and child tables<br/>deterministic _sl_id]
    D --> E[(DuckDB tables)]
    E --> F[Rebuild<br/>documents from tables]
    E --> G[Audit<br/>array lengths and numeric sums]
    A --> G
    F --> H[Compare with source<br/>under one canonical form]
    G --> I[PASS or FAIL]
```

* `types`: the lattice NULL, BOOL, BIGINT, DECIMAL(p,s), VARCHAR plus OBJECT and ARRAY. `join` follows NULL to anything, BIGINT to DECIMAL and DECIMAL to a wider DECIMAL (capped at 38 digits); every other pair is a conflict.
* `shred`: objects flatten into parent columns joined with `__`; each array becomes a child table named by path with `_sl_id`, `_sl_parent_id`, `_sl_root_id` and `_sl_idx`. The parent gets an `<array>__n` length column, null when the key is absent, so `[]` and a missing key stay distinct.
* `schema`: the registry, persisted in `_sl_schema_history`. Conflicts go to `<col>__v_<bool|bigint|decimal|text|json>`; a scalar where an object was flattened goes to `<object>__v_<type>`. Keys that collide case-insensitively are renamed deterministically and the rename is recorded.
* `load`: a newer version of a root (by `updated_at`, ties to the later line) deletes the root's subtree by `_sl_root_id` and inserts the new one. Older versions are skipped and counted.
* `rebuild`, `views`, `audit`, `baseline`: reconstruction, `<table>_typed` views, the audit, and the naive flattener kept for comparison.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

nested-json-loader synth --seed 11 --out out
for n in 1 2 3; do
  nested-json-loader load out/orders-v$n.jsonl --db orders.duckdb \
    --root orders --key id --updated-at updated_at
done
nested-json-loader schema --db orders.duckdb
nested-json-loader rebuild --db orders.duckdb --id 7
nested-json-loader audit --db orders.duckdb \
  --source out/orders-v1.jsonl --source out/orders-v2.jsonl --source out/orders-v3.jsonl \
  --revenue line_items:price:quantity
```

## Example output

Generating three API versions (the last batch re-sends 40 earlier orders with a later `updated_at` and 3 with an older one):

```text
out/orders-v1.jsonl  250 documents
out/orders-v2.jsonl  200 documents
out/orders-v3.jsonl  193 documents
out/truth.json
re-sends in the last batch: 40 newer, 3 stale
```

Loading each batch:

```text
batch 1  orders-v1.jsonl: 250 documents, 250 loaded (0 replaced earlier versions), 0 skipped as older
rows per table:
  orders                                       250
  orders__note_attributes                      365
  orders__line_items                           830
  orders__fulfillments                         249
  orders__line_items__discount_allocations     874
  orders__fulfillments__tracking_numbers       490
schema changes:
  table_added   orders  (columns=13)
  table_added   orders__note_attributes  (columns=7)
  table_added   orders__line_items  (columns=6)
  table_added   orders__fulfillments  (columns=3)
  table_added   orders__line_items__discount_allocations  (columns=2)
  table_added   orders__fulfillments__tracking_numbers  (columns=1)
uncastable text in orders__note_attributes.value: 58
...
batch 2  orders-v2.jsonl: 200 documents, 200 loaded (0 replaced earlier versions), 0 skipped as older
rows per table:
  orders                                       450
  orders__note_attributes                      661
  orders__line_items                          1519
  orders__fulfillments                         461
  orders__line_items__discount_allocations    1528
  orders__fulfillments__tracking_numbers       906
schema changes:
  variant_added orders__line_items.price__v_text
uncastable text in orders__note_attributes.value: 113
uncastable text in orders__line_items.price: 2
...
batch 3  orders-v3.jsonl: 193 documents, 190 loaded (40 replaced earlier versions), 3 skipped as older
rows per table:
  orders                                       600
  orders__note_attributes                      878
  orders__line_items                          1994
  orders__fulfillments                         649
  orders__line_items__discount_allocations    1984
  orders__fulfillments__tracking_numbers      1239
  orders__refunds                               64
  orders__refunds__refund_line_items            91
schema changes:
  table_added   orders__refunds  (columns=3)
  table_added   orders__refunds__refund_line_items  (columns=3)
  variant_added orders.shipping_address__v_text
  widened       orders.total_weight_grams  (BIGINT -> DECIMAL(20,1))
uncastable text in orders__note_attributes.value: 159
uncastable text in orders__line_items.price: 2
```

Schema history:

```text
history:
  batch 1  table_added   orders  columns=13
  batch 1  table_added   orders__note_attributes  columns=7
  batch 1  table_added   orders__line_items  columns=6
  batch 1  table_added   orders__fulfillments  columns=3
  batch 1  table_added   orders__line_items__discount_allocations  columns=2
  batch 1  table_added   orders__fulfillments__tracking_numbers  columns=1
  batch 2  variant_added orders__line_items.price__v_text
  batch 3  table_added   orders__refunds  columns=3
  batch 3  table_added   orders__refunds__refund_line_items  columns=3
  batch 3  variant_added orders.shipping_address__v_text
  batch 3  widened       orders.total_weight_grams  BIGINT -> DECIMAL(20,1)
```

Audit (excerpt):

```text
latest raw documents: 600
array lengths (child rows = sum of parent __n = raw array elements)
  fulfillments                           rows    649  sum(__n)    649  raw    649  ok
  fulfillments.tracking_numbers          rows   1239  sum(__n)   1239  raw   1239  ok
  line_items                             rows   1994  sum(__n)   1994  raw   1994  ok
  line_items.discount_allocations        rows   1984  sum(__n)   1984  raw   1984  ok
numeric leaf sums (raw documents vs tables)
  line_items.discount_allocations.amount raw     20307.45  tables     20307.45  ok
  line_items.price                       raw    198335.37  tables    198335.37  ok
  total_weight_grams                     raw    1430597.0  tables    1430597.0  ok
naive flatten: 12122 rows for 600 documents
revenue = sum(line_items.price x line_items.quantity)
  raw documents           1470296.97
  nested-json-loader      1470296.97  ok
  naive flatten           9052133.62  MISMATCH (6.16x)
result: PASS
```

The naive flattener reports 12,122 rows for 600 documents and, with `--revenue`, a revenue 6.16 times the true figure, because every line item repeats once per fulfillment and tracking number. On the two-order fixture in `tests/fixtures/fan_out.jsonl` the true revenue is 27.50 and the naive total is 47.50.

## Design decisions

* **Lossless widening only.** `join` allows NULL to anything, BIGINT to DECIMAL and DECIMAL to a wider DECIMAL. Hypothesis checks that it is commutative, associative and idempotent. A column is never narrowed: loading a BIGINT into a DECIMAL column keeps DECIMAL and logs nothing. The cost is that a column can only get wider over time.
* **Variant columns instead of coercion.** A value that does not fit goes to `<col>__v_<type>`; `"N/A"` in a price column stays as text. The `<table>_typed` views recover text only when it has the exact shape of a value of the column type and survives the cast unchanged (DuckDB's bare `TRY_CAST` would turn `'19.999'` into 20.00, `'1.5'` into 2 and `'0x10'` into 16), and count the rest, so the information loss is a visible number rather than a silent NULL.
* **Digit cap is a conflict.** A widening that would need more than 38 digits is treated as a conflict and the value is diverted, because DuckDB DECIMAL cannot hold it exactly.
* **Deterministic ids.** `_sl_id` is the first 16 hex characters of a sha256 over parent id, path and index (over the key for root rows). Reloads produce the same ids, which makes a replacement a delete-by-`_sl_root_id` plus an insert and makes loading idempotent. Ids depend on array position, so a reordered array is a different set of rows.
* **Array length columns.** `<array>__n` is null when the key is missing and 0 for `[]`. It costs one column per array and makes the audit and the exact rebuild possible.
* **Key identity is its text.** A root is identified by the text of its key value, so the integer `1` and the string `"1"` are the same root and the later one replaces the earlier.
* **One canonical form.** Rebuilt documents equal their source when null-valued keys equal missing keys, numbers compare as Decimal values and key order is ignored. This is the equality used by the property tests and the audit.

## Testing

```bash
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
```

The last full run (`GITHUB_ACTIONS=true CI=true COLUMNS=80 pytest -q`) passed 67 tests with no warnings.

Hypothesis tests cover the lattice laws and the round trip of random nested documents (depth up to 4, arrays up to length 4, mixed scalar types). The synthetic batches are loaded in the tests and checked against the generator's own ground truth.

## Project layout

```text
src/nested_json_loader/
  types.py      type lattice and join
  shred.py      document to logical rows, deterministic ids
  schema.py     registry, additive DDL, variant columns, history
  load.py       batch loader with root-key merge
  rebuild.py    tables back to documents
  views.py      <table>_typed views
  audit.py      length and sum checks against raw payloads
  baseline.py   naive cross-join flattener
  canonical.py  canonical form for equality
  jsonio.py     exact-number JSON reading and writing
  synth.py      seeded generator for three API versions
  cli.py        typer command line
tests/          lattice, shredding, schema, round trip, loading, audit, views, CLI
```

## License

MIT
