"""Turn DummyJSON carts (public sample data) into a 50-order stress batch for `cli.py sync`.

    curl -o carts.json "https://dummyjson.com/carts?limit=0"
    python -I tools/dummyjson_batch.py carts.json samples/dummyjson_50.json

Standard library only, and it never runs anything from the input: the file is parsed as data.

The batch, in arrival order (a resend or a bad record shows up after every 8 good orders):
  40 valid    one order per cart line (cart 1 line 1, cart 1 line 2, ...). Quantity >= 4 is a
              wholesale order, which the ERP API does not support -> the agent must use the browser.
              Prices stay JSON floats as the upstream sent them; three records carry recoverable
              dirt (quantity as a string, padded customer code, price as a string).
   5 resends  exact copies of earlier orders -> must be skipped, never written twice.
   5 invalid  must fail fast and write nothing:
              DJ-BAD-01  product title used as SKU            -> ERP 400
              DJ-BAD-02  quantity 0                           -> ERP 400
              DJ-BAD-03  price with 3 decimals                -> ERP 400
              DJ-BAD-04  customer code missing                -> rejected by the agent before any call
              DJ-001-01#R  same content as DJ-001-01, id has '#' -> ERP 400 (and must never be
                         mistaken for DJ-001-01, which already exists)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

VALID = 40
RESEND_OF = (0, 10, 20, 30, 39)  # indexes into the valid orders


def valid_orders(carts: list[dict], count: int = VALID) -> list[dict]:
    orders: list[dict] = []
    for cart in carts:
        for line_no, product in enumerate(cart["products"], start=1):
            qty = int(product["quantity"])
            orders.append(
                {
                    "external_order_id": f"DJ-{int(cart['id']):03d}-{line_no:02d}",
                    "customer_code": f"C{int(cart['userId']):04d}",
                    "sku": f"DJP-{int(product['id']):04d}",
                    "quantity": qty,
                    "unit_price": product["price"],
                    "order_type": "wholesale" if qty >= 4 else "retail",
                }
            )
            if len(orders) == count:
                return orders
    raise SystemExit(f"need {count} cart lines, the file has only {len(orders)}")


def dirty_but_recoverable(orders: list[dict]) -> None:
    orders[5]["quantity"] = str(orders[5]["quantity"])
    orders[7]["customer_code"] = f"  {orders[7]['customer_code']} "
    orders[9]["unit_price"] = str(orders[9]["unit_price"])


def invalid_orders(carts: list[dict], first: dict) -> list[dict]:
    title = str(carts[0]["products"][0]["title"])
    base = {k: first[k] for k in ("customer_code", "quantity", "unit_price", "order_type")}
    return [
        {"external_order_id": "DJ-BAD-01", **base, "sku": title, "order_type": "retail"},
        {"external_order_id": "DJ-BAD-02", **base, "sku": first["sku"], "quantity": 0, "order_type": "retail"},
        {"external_order_id": "DJ-BAD-03", **base, "sku": first["sku"], "unit_price": 12.345, "order_type": "retail"},
        {"external_order_id": "DJ-BAD-04", **base, "sku": first["sku"], "customer_code": None, "order_type": "retail"},
        {**first, "external_order_id": first["external_order_id"] + "#R"},
    ]


def build(carts: list[dict]) -> list[dict]:
    good = valid_orders(carts)
    dirty_but_recoverable(good)
    resends = [dict(good[i]) for i in RESEND_OF]
    bad = invalid_orders(carts, good[0])
    batch: list[dict] = []
    for i, order in enumerate(good, start=1):
        batch.append(order)
        if i % 8 == 0:
            batch.append(resends.pop(0))
            batch.append(bad.pop(0))
    batch.extend(resends + bad)
    return batch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("carts_json", help="response of https://dummyjson.com/carts?limit=0")
    parser.add_argument("out", help="where to write the batch (JSON array for `cli.py sync`)")
    args = parser.parse_args(argv)
    carts = json.loads(Path(args.carts_json).read_text(encoding="utf-8"))["carts"]
    batch = build(carts)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(batch, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    wholesale = sum(1 for o in batch[:] if o.get("order_type") == "wholesale")
    print(f"wrote {len(batch)} orders to {args.out} ({wholesale} wholesale)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
