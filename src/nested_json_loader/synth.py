"""Seeded generator for a storefront Orders API that drifts across three versions.

All data is synthetic. The injected patterns the loader has to survive:

* v1 (orders 1-250): prices are JSON numbers, ``total_weight_grams`` is an integer,
  ``shipping_address`` is an object or null, and ``note_attributes[].value`` already mixes
  strings, numbers, booleans and objects.
* v2 (orders 251-450): line-item ``price`` becomes a decimal string such as "19.99"; exactly two
  prices are "N/A".
* v3 (orders 451-600): a ``refunds[]`` array with ``refund_line_items[]`` appears,
  ``total_weight_grams`` takes decimals such as 1250.5, and pickup orders send
  ``shipping_address: "PICKUP"``. The batch also re-sends 40 earlier orders with a later
  ``updated_at`` (status change, a line item removed, an extra fulfillment) and 3 stale
  re-sends with an older ``updated_at``.
"""

from __future__ import annotations

import copy
import json
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import jsonio

BATCH_RANGES = ((1, 250), (251, 450), (451, 600))
N_NEWER = 40
N_STALE = 3
N_NA_PRICES = 2
_BASE = datetime(2026, 3, 1, 8, 0, 0)
_CITIES = ["Austin", "Lyon", "Osaka", "Leeds", "Porto", "Gdansk", "Recife"]
_COUNTRIES = ["US", "FR", "JP", "GB", "PT", "PL", "BR"]
_NOTE_NAMES = ["gift_message", "delivery_window", "po_number", "channel", "loyalty_tier"]
_WORDS = ["leave at door", "fragile", "evening", "wholesale", "gold", "web", "ring twice"]
_CODES = ["SPRING10", "WELCOME", "BULK5", "VIP", "FREESHIP"]
_STATUSES = ["open", "paid", "partially_fulfilled"]


@dataclass
class Synth:
    batches: list[list[dict[str, Any]]]
    na_order_ids: list[int] = field(default_factory=list)
    newer_ids: list[int] = field(default_factory=list)
    stale_ids: list[int] = field(default_factory=list)


def _ts(minutes: int) -> str:
    return (_BASE + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _money(rng: random.Random, low: int, high: int) -> Decimal:
    return Decimal(rng.randint(low, high)).scaleb(-2)


def _note_value(rng: random.Random) -> Any:
    kind = rng.choice(["text", "int", "decimal", "bool", "object"])
    if kind == "text":
        return rng.choice(_WORDS)
    if kind == "int":
        return rng.randint(1, 999)
    if kind == "decimal":
        return _money(rng, 100, 9999)
    if kind == "bool":
        return rng.random() < 0.5
    return {"unit": rng.choice(["kg", "lb"]), "amount": rng.randint(1, 50)}


def _order(rng: random.Random, i: int, version: int) -> dict[str, Any]:
    lines = []
    for j in range(rng.randint(1, 6)):
        price = _money(rng, 199, 49999)
        lines.append(
            {
                "id": i * 100 + j,
                "sku": f"SKU-{rng.randint(100, 999)}",
                "title": f"Item {rng.randint(1, 80)}",
                "quantity": rng.randint(1, 5),
                "price": price if version == 1 else format(price, "f"),
                "discount_allocations": [
                    {"code": rng.choice(_CODES), "amount": _money(rng, 50, 2000)}
                    for _ in range(rng.randint(0, 2))
                ],
            }
        )
    fulfillments = [
        {
            "id": i * 10 + k,
            "status": rng.choice(["success", "pending"]),
            "tracking_numbers": [
                f"1Z{rng.randint(10**8, 10**9 - 1)}" for _ in range(rng.randint(1, 3))
            ],
        }
        for k in range(rng.randint(0, 2))
    ]
    address: Any
    roll = rng.random()
    if version < 3:
        address = None if roll < 0.15 else _address(rng)
    else:
        address = None if roll < 0.15 else "PICKUP" if roll < 0.3 else _address(rng)
    weight: Any = rng.randint(100, 5000)
    if version == 3:
        weight = Decimal(rng.randint(1000, 40000)).scaleb(-1)
    order = {
        "id": i,
        "name": f"#{1000 + i}",
        "status": rng.choice(_STATUSES),
        "currency": "USD",
        "created_at": _ts(i * 7),
        "updated_at": _ts(i * 7 + 1),
        "total_weight_grams": weight,
        "shipping_address": address,
        "note_attributes": [
            {"name": rng.choice(_NOTE_NAMES), "value": _note_value(rng)}
            for _ in range(rng.randint(0, 3))
        ],
        "line_items": lines,
        "fulfillments": fulfillments,
    }
    if version == 3:
        order["refunds"] = _refunds(rng, i, lines)
    return order


def _address(rng: random.Random) -> dict[str, Any]:
    n = rng.randrange(len(_CITIES))
    return {"city": _CITIES[n], "country": _COUNTRIES[n], "zip": f"{rng.randint(10000, 99999)}"}


def _refunds(rng: random.Random, i: int, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if rng.random() >= 0.25:
        return []
    out = []
    for r in range(rng.randint(1, 2)):
        picked = rng.sample(lines, k=min(len(lines), rng.randint(1, 2)))
        out.append(
            {
                "id": i * 10 + r,
                "amount": _money(rng, 100, 9999),
                "refund_line_items": [
                    {"line_item_id": li["id"], "quantity": 1, "subtotal": _money(rng, 100, 9999)}
                    for li in picked
                ],
            }
        )
    return out


def generate(seed: int = 11) -> Synth:
    rng = random.Random(seed)
    batches: list[list[dict[str, Any]]] = []
    for version, (low, high) in enumerate(BATCH_RANGES, 1):
        batches.append([_order(rng, i, version) for i in range(low, high + 1)])
    synth = Synth(batches)

    v2 = {o["id"]: o for o in batches[1]}
    synth.na_order_ids = sorted(rng.sample(sorted(v2), N_NA_PRICES))
    for oid in synth.na_order_ids:
        v2[oid]["line_items"][0]["price"] = "N/A"

    first, second = batches[0], batches[1]
    eligible = [o for o in first + second if len(o["line_items"]) >= 2]
    eligible = [o for o in eligible if o["id"] not in synth.na_order_ids]
    chosen = rng.sample(eligible, N_NEWER + N_STALE)
    for n, original in enumerate(chosen[:N_NEWER]):
        newer = copy.deepcopy(original)
        newer["updated_at"] = _ts(10_000 + n)
        newer["status"] = "fulfilled" if n % 2 else "cancelled"
        newer["line_items"].pop()
        newer["fulfillments"].append(
            {"id": newer["id"] * 10 + 9, "status": "success", "tracking_numbers": [f"1Z9{n:08d}"]}
        )
        batches[2].append(newer)
        synth.newer_ids.append(newer["id"])
    for original in chosen[N_NEWER:]:
        stale = copy.deepcopy(original)
        stale["updated_at"] = _ts(original["id"] * 7 - 5)
        stale["status"] = "stale"
        stale["line_items"] = stale["line_items"][:1]
        batches[2].append(stale)
        synth.stale_ids.append(stale["id"])
    return synth


def latest_documents(batches: list[list[dict[str, Any]]]) -> dict[int, dict[str, Any]]:
    """Newest version of every order (ISO timestamps compare as text); later line wins ties."""
    best: dict[int, dict[str, Any]] = {}
    for batch in batches:
        for doc in batch:
            cur = best.get(doc["id"])
            if cur is None or doc["updated_at"] >= cur["updated_at"]:
                best[doc["id"]] = doc
    return best


def _price(value: Any) -> Decimal | None:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(value)
    except (ArithmeticError, TypeError, ValueError):
        return None


def ground_truth(batches: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Facts computed straight from the generated documents, used as the test oracle."""
    latest = latest_documents(batches)
    revenue = Decimal(0)
    uncastable = 0
    lines = 0
    for doc in latest.values():
        for item in doc["line_items"]:
            lines += 1
            price = _price(item["price"])
            if price is None:
                uncastable += 1
            else:
                revenue += price * item["quantity"]
    return {
        "orders": len(latest),
        "line_items": lines,
        "revenue": format(revenue, "f"),
        "uncastable_prices": uncastable,
    }


def write_batches(synth: Synth, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for n, batch in enumerate(synth.batches, 1):
        path = out_dir / f"orders-v{n}.jsonl"
        path.write_text("".join(jsonio.dumps(d) + "\n" for d in batch), encoding="utf-8")
        paths.append(path)
    truth = out_dir / "truth.json"
    truth.write_text(json.dumps(ground_truth(synth.batches), indent=2) + "\n", encoding="utf-8")
    return [*paths, truth]
