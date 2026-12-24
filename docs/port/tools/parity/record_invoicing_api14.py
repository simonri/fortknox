"""Re-record the invoicing.api.14 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api14.py  # writes the fixtures below

Fixtures (under invoicing/), all through invoicing_api14_oracle.ts:
  sales_order_normalize_lines   lines.ts normalizeSalesOrderLines            api.sales_orders.lines.normalize_sales_order_lines
  sales_order_round_qty         progress.ts roundQty                         api.sales_orders.progress.round_qty
  sales_order_qty_greater       progress.ts qtyGreater                       api.sales_orders.progress.qty_greater
  sales_order_progress          progress.ts deliveryProgress/invoicingProgress  delivery_progress / invoicing_progress
  sales_order_with_invoiced     progress.ts withInvoicedQuantities           api.sales_orders.progress.with_invoiced_quantities
  sales_order_pick_lines        create-invoice-from-order.ts pickLines (+ deliveryDateFor on the pick)
                                                                             api.sales_orders.create_invoice.pick_lines
  sales_order_delivery_date     create-invoice-from-order.ts deliveryDateFor  api.sales_orders.create_invoice.delivery_date_for
  voucher_amount_band           voucher-matching-shared.ts candidateAmountBand  api.invoices.voucher_matching_shared.candidate_amount_band
  voucher_date_within_days      voucher-matching-shared.ts isDateWithinDays  api.invoices.voucher_matching_shared.is_date_within_days
  voucher_matches               voucher-matching.ts findMatchingVouchersForInvoice over a fake client answering the
                                case's seeded rows    api.invoices.voucher_matching.find_matching_vouchers_for_invoice

Quantities and amounts are the doubles the TS saw: differences such as 7.5 - 6.9 and 0.1 + 0.2, values a hair either
side of the 1e-6 quantity step and the 5e-7 epsilon, tiny negatives (Math.round's -0), half-öre line VAT, discounts that
land on half öre, band floors clamped at 0 and the 500 pad cap, and for the scorer: exact remaining / total / ±1% fuzzy
amounts summed over sub-öre multi-line vouchers, the invoice number in the text, customer names, the ±7-day date bump
(and its 0.989 cap), equal confidences on one date (the stable sort), small limits, already-linked entries, locked and
closed periods (and a failed period read), opening_balance / storno entries, foreign invoices read on
amount_in_currency (both signs) or through the SEK-booked fallback, null invoice currencies, vouchers other invoices use
in part, in full or in another currency, vouchers with more left than the invoice needs (include_shared), one named by its
number, and on the 19xx side vouchers that book no sale. sales_order_normalize_lines and the voucher_* fixtures are
recorded at f55bc8614; the others at b0b481b9d until the chunks owning their subjects re-record them.
"""

import json
import math
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
ORACLE = "parity:invoicing_api14_oracle.ts"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 2026112414


def encode(value: object) -> object:
  if isinstance(value, float):
    if math.isnan(value):
      return {"$num": "NaN"}
    if math.isinf(value):
      return {"$num": "Infinity" if value > 0 else "-Infinity"}
    if value == 0 and math.copysign(1, value) < 0:
      return {"$num": "-0"}
    return value
  if isinstance(value, dict):
    return {k: encode(v) for k, v in value.items()}
  if isinstance(value, list):
    return [encode(v) for v in value]
  return value


def record(export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": encode(args)} for args in cases]}))
    subprocess.run(["node", str(RUN), ORACLE, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz"), "--conditions", "react-server"], check=True)


# ── quantities ──────────────────────────────────────────────────────────────────────────────────────────────────

QTY_BASES = [7.5, 6.9, 0.1, 0.2, 0.3, 1.1, 2.2, 3.3, 0.7, 1.15, 2.675, 1.005, 10.0, 3.0, 0.000001, 0.0000005, 1.0000005, 100.123456]


def qty(rng: random.Random) -> float:
  roll = rng.random()
  if roll < 0.35:
    return rng.choice(QTY_BASES)
  if roll < 0.6:
    return round(rng.uniform(0, 50), rng.choice([0, 1, 2, 3, 6]))
  if roll < 0.8:
    return rng.choice(QTY_BASES) + rng.choice(QTY_BASES) - rng.choice(QTY_BASES)
  return float(rng.randint(0, 20))


def drift(rng: random.Random) -> float:
  """A difference or sum computed in doubles, the way the TS derived quantities."""
  a, b = qty(rng), qty(rng)
  return rng.choice([a - b, a + b, b - a, a * 3 - b, a / 3])


def round_qty_cases(rng: random.Random) -> list[list[object]]:
  fixed = [
    7.5 - 6.9,
    0.1 + 0.2,
    0.3 - 0.1,
    1.1 * 3,
    0.0,
    -0.0,
    0.0000005,
    0.0000004999,
    0.00000049999999999,
    -0.0000005,
    -0.0000004,
    -0.0000001,
    1e-12,
    -1e-12,
    0.0000015,
    0.0000025,
    1.0000005,
    2.0000005,
    1e9 + 0.0000005,
    123456.7890125,
    -7.5 + 6.9,
    2.675,
    1.005,
    4.35 * 100,
  ]
  cases: list[list[object]] = [[v] for v in fixed]
  for _ in range(3000):
    roll = rng.random()
    if roll < 0.5:
      v = drift(rng)
    elif roll < 0.75:
      step = rng.randint(-5_000_000, 5_000_000)
      v = step / 1e6 + rng.choice([0.0, 5e-7, -5e-7, 4.9e-7, 5.1e-7, 1e-9, -1e-9])
    else:
      v = rng.uniform(-1, 1) * 10 ** rng.randint(-8, 6)
    cases.append([v])
  return cases


def qty_greater_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[0.6, 7.5 - 6.9], [7.5 - 6.9, 0.6], [0.3, 0.1 + 0.2], [0.1 + 0.2, 0.3], [1.0000005, 1.0], [1.0000006, 1.0], [0.0, 0.0]]
  for _ in range(2000):
    a = qty(rng)
    b = rng.choice([a, a + 5e-7, a - 5e-7, a + 4e-7, a - 6e-7, drift(rng), qty(rng), a + 1e-6])
    cases.append([a, b] if rng.random() < 0.5 else [b, a])
  return cases


def order_item(rng: random.Random, n: int) -> dict[str, object]:
  if rng.random() < 0.12:
    return {"id": f"item-{n}", "line_type": "text", "description": "Text", "quantity": 0, "delivered_qty": 0, "sort_order": n}
  quantity = rng.choice([qty(rng), qty(rng), 0.0, 7.5, 1.0])
  quantity = max(quantity, 0.0)
  delivered = rng.choice([0.0, quantity, quantity, round(quantity * rng.random(), 3), quantity - 5e-7, quantity + 4e-7, 6.9 if quantity == 7.5 else quantity])
  item: dict[str, object] = {
    "id": f"item-{n}",
    "line_type": "product",
    "description": f"Rad {n}",
    "quantity": quantity,
    "delivered_qty": max(delivered, 0.0),
    "sort_order": n,
  }
  if rng.random() < 0.8:
    item["invoiced_qty"] = rng.choice([0.0, quantity, round(quantity * rng.random(), 2), 6.9 if quantity == 7.5 else 0.1 + 0.2, quantity - 4e-7, delivered])
  if rng.random() < 0.3:
    inv = item.get("invoiced_qty", 0.0)
    item["remaining_qty"] = rng.choice([quantity - inv, max(0.0, quantity - inv), 0.0, -0.0000001])  # type: ignore[operator]
  roll = rng.random()
  if roll < 0.6:
    item["last_delivery_date"] = (date(2026, 3, 1) + timedelta(days=rng.randint(0, 60))).isoformat()
  elif roll < 0.8:
    item["last_delivery_date"] = None
  return item


def progress_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[[]]]
  for _ in range(1500):
    cases.append([[order_item(rng, n) for n in range(rng.randint(0, 5))]])
  return cases


def with_invoiced_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(1500):
    items = [order_item(rng, n) for n in range(rng.randint(0, 5))]
    for item in items:
      item.pop("invoiced_qty", None)
      item.pop("remaining_qty", None)
    pairs = []
    for item in items:
      if rng.random() < 0.7:
        q = float(item["quantity"])  # type: ignore[arg-type]
        pairs.append([item["id"], rng.choice([q, drift(rng), 6.9, 0.1 + 0.2, q + 4e-7, q - 6e-7, q + 0.5, 0.0, abs(drift(rng))])])
    if rng.random() < 0.1:
      pairs.append(["stray", 1.0])
    cases.append([items, {"$map": encode(pairs)}])
  return cases


def pick_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(2500):
    items = [order_item(rng, n) for n in range(rng.randint(0, 5))]
    order = {"items": items}
    roll = rng.random()
    input_: dict[str, object] = {}
    if roll < 0.45:
      lines = []
      for _ in range(rng.randint(1, 4)):
        target = rng.choice([*(i["id"] for i in items), "missing"]) if items else "missing"
        if items and rng.random() < 0.95 and target == "missing":
          target = rng.choice(items)["id"]
        base = next((i for i in items if i["id"] == target), None)
        remaining = float(base["quantity"]) - float(base.get("invoiced_qty", 0.0)) if base else 1.0  # type: ignore[arg-type]
        lines.append({"sales_order_item_id": target, "quantity": max(0.0, rng.choice([remaining, remaining / 2, 0.1, 0.2, 0.0, remaining + 4e-7, remaining + 2e-6, qty(rng)]))})
      input_["lines"] = lines
    elif roll < 0.55:
      input_["lines"] = []
    if rng.random() < 0.6:
      input_["mode"] = rng.choice(["remaining", "delivered"])
    cases.append([order, input_])
  return cases


def delivery_date_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[[]]]
  for _ in range(1500):
    picked = []
    for n in range(rng.randint(1, 4)):
      item = order_item(rng, n)
      undelivered = float(item["delivered_qty"]) - float(item.get("invoiced_qty", 0.0))  # type: ignore[arg-type]
      picked.append({"item": item, "quantity": max(0.0, rng.choice([undelivered, undelivered + 4e-7, undelivered + 6e-7, undelivered / 2, qty(rng)]))})
    cases.append([picked])
  return cases


# ── order lines ─────────────────────────────────────────────────────────────────────────────────────────────────

CUSTOMERS = [
  {"customer_type": "individual", "vat_number_validated": False, "country": "SE"},
  {"customer_type": "swedish_business", "vat_number_validated": False, "country": "SE"},
  {"customer_type": "swedish_business"},
  {"customer_type": "eu_business", "vat_number_validated": True, "country": "DE"},
  {"customer_type": "eu_business", "vat_number_validated": False, "country": "FI"},
  {"customer_type": "eu_business", "vat_number_validated": True, "country": None},
  {"customer_type": "non_eu_business", "vat_number_validated": False, "country": "US"},
  {"customer_type": "non_eu_business", "country": "NO"},
  {"customer_type": "individual", "country": "DE"},
]
PRICES = [0.1, 0.2, 0.125, 0.025, 99.99, 1.005, 2.675, 4.35, 19.9, 0.01, 1000.0, 333.33, -50.0, 12.5, 0.3]


def line_item(rng: random.Random, n: int) -> dict[str, object]:
  if rng.random() < 0.1:
    item: dict[str, object] = {"line_type": "text", "description": f"Avsnitt {n}", "quantity": 0, "unit": "", "unit_price": 0}
    if rng.random() < 0.5:
      item["id"] = f"line-{n}"
    return item
  item = {
    "description": f"Vara {n}",
    "quantity": rng.choice([qty(rng), 1.0, 2.0, 3.0, 7.5, 0.5]),
    "unit": rng.choice(["st", "tim", "kg"]),
    "unit_price": rng.choice(PRICES) if rng.random() < 0.6 else round(rng.uniform(-100, 5000), rng.choice([0, 2, 2, 3])),
  }
  if rng.random() < 0.5:
    item["line_type"] = "product"
  if rng.random() < 0.5:
    item["id"] = f"line-{n}"
  roll = rng.random()
  if roll < 0.3:
    item["discount_percent"] = rng.choice([0.0, 10.0, 12.5, 33.33, 50.0, 2.5, 100.0, 7.0])
  elif roll < 0.4:
    item["discount_percent"] = None
  if rng.random() < 0.7:
    item["vat_rate"] = rng.choice([25.0, 25.0, 12.0, 6.0, 0.0, 0.0, 7.0])
  if rng.random() < 0.3:
    item["article_id"] = rng.choice([None, f"article-{n}"])
  if rng.random() < 0.3:
    item["revenue_account"] = rng.choice([None, "3001", "3041"])
  if rng.random() < 0.3:
    item["dimensions"] = rng.choice([{}, {"1": "100"}, {"6": "P1", "1": "200"}])
  return item


def normalize_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[[], CUSTOMERS[0]]]
  for _ in range(2500):
    customer = rng.choice(CUSTOMERS)
    items = [line_item(rng, n) for n in range(rng.randint(1, 6))]
    if customer["customer_type"] != "swedish_business" and customer["customer_type"] != "individual" and rng.random() < 0.6:
      for item in items:
        if "vat_rate" in item:
          item["vat_rate"] = 0.0
    cases.append([items, customer])
  return cases


# ── voucher matching ────────────────────────────────────────────────────────────────────────────────────────────

BASES = [1000.0, 0.3, 1234.56, 99.99, 12500.0, 60000.0, 49999.99, 0.01, 0.02, 0.05, 1.0, 250.5, 100000.0, 7.5]


def amount_band_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[0.0, 0.0], [0.01, 0.01], [50000.0, 50000.0], [49999.99, 50000.01], [0.02, 0.0], [0.0, 0.02]]
  for _ in range(2500):
    total = rng.choice(BASES) if rng.random() < 0.4 else round(rng.uniform(0, 200000), rng.choice([0, 2, 3]))
    remaining = rng.choice([total, total / 2, total - 0.01, round(total * rng.random(), 2), total + 1, 0.0, 0.1 + 0.2])
    cases.append([remaining, total] if rng.random() < 0.85 else [total, remaining])
  return cases


def date_within_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [["2026-03-01", "2026-03-08", 7], ["2026-03-01", "2026-03-09", 7], ["2026-03-08", "2026-03-01", 7], ["", "2026-03-01", 7], ["not-a-date", "2026-03-01", 7]]
  for _ in range(600):
    a = date(2026, 3, 1) + timedelta(days=rng.randint(-20, 20))
    b = date(2026, 3, 1) + timedelta(days=rng.randint(-20, 20))
    cases.append([a.isoformat(), b.isoformat(), rng.choice([7, 0, 1, 90])])
  return cases


NAMES = ["Acme Konsult AB", "Kalle Anka", "AB", "Öresund Bygg AB", "Nordic Ltd", None]
DESCRIPTIONS = ["Inbetalning", "Betalning från kund", "Acme betalar", "KALLE ANKA", "öresund bygg inbetalning", "Bankgiro", "Nordic", ""]


def invoice_for(rng: random.Random) -> dict[str, object]:
  total = rng.choice(BASES) if rng.random() < 0.5 else round(rng.uniform(1, 80000), 2)
  roll = rng.random()
  paid = 0.0
  if roll < 0.55:
    remaining: object = total
  elif roll < 0.7:
    paid = round(total * rng.choice([0.25, 0.5, 0.333]), 2)
    remaining = round(total - paid, 2)
  elif roll < 0.8:
    remaining = None
    paid = rng.choice([0.0, round(total / 3, 2)])
  elif roll < 0.88:
    remaining = 0.0
    paid = rng.choice([0.0, total, round(total / 2, 2), total + 1])
  elif roll < 0.94:
    remaining = str(total)
  else:
    remaining = rng.choice([0.004, 0.005, 0.006, 0.01])
  invoice: dict[str, object] = {
    "id": "invoice-1",
    "invoice_number": rng.choice(["1042", "2026-17", "F7", "88", None]),
    "total": total,
    "remaining_amount": remaining,
    "paid_amount": paid if rng.random() < 0.9 else None,
    "currency": rng.choice(["SEK"] * 6 + ["EUR", "USD", None]),
    "exchange_rate": rng.choice([11.2, 11.2, 10.95, None]),
    "due_date": (date(2026, 3, 1) + timedelta(days=rng.randint(-40, 40))).isoformat(),
  }
  if rng.random() < 0.8:
    invoice["customer"] = {"name": rng.choice(NAMES)}
  return invoice


def remaining_of(invoice: dict[str, object]) -> float:
  r = invoice["remaining_amount"]
  if isinstance(r, float) and r > 0:
    return r
  return max(0.0, float(invoice["total"]) - float(invoice["paid_amount"] or 0.0))  # type: ignore[arg-type]


def matched_amount(rng: random.Random, remaining: float, total: float) -> float:
  target = rng.choice([remaining, remaining, total, remaining])
  return max(
    0.01,
    rng.choice(
      [
        target,
        target,
        target + 0.004,
        target - 0.004,
        target + 0.005,
        target + 0.006,
        target * 1.009,
        target * 0.991,
        target * 1.011,
        target + 499.0,
        target + 501.0,
        round(target * 1.005, 3),
        round(target + 0.0049, 4),
        round(rng.uniform(0.01, target * 2 + 1), 2),
        round(target * rng.choice([2, 3, 5.5]), 2),
      ]
    ),
  )


def split(rng: random.Random, amount: float) -> list[float]:
  pieces = rng.choice([1, 1, 1, 2, 3])
  if pieces == 1:
    return [amount]
  if rng.random() < 0.3 and amount > 0.3:
    return [0.1, 0.2, amount - 0.3]
  cuts = sorted(round(rng.uniform(0, amount), rng.choice([2, 3])) for _ in range(pieces - 1))
  parts, last = [], 0.0
  for c in cuts:
    parts.append(c - last)
    last = c
  parts.append(amount - last)
  return [p for p in parts if p > 0] or [amount]


def voucher_case(rng: random.Random) -> list[object]:
  invoice = invoice_for(rng)
  method = rng.choice(["accrual", "accrual", "cash", None])
  is_cash = method == "cash"
  prefix_account = rng.choice(["1930", "1920", "1910"]) if is_cash else rng.choice(["1510", "1511", "1519"])
  currency = invoice["currency"]
  foreign = currency not in ("SEK", None)
  remaining = remaining_of(invoice)
  total = float(invoice["total"])  # type: ignore[arg-type]
  due = date.fromisoformat(str(invoice["due_date"]))
  shared_date = (due + timedelta(days=rng.choice([0, 3, 30]))).isoformat()
  entries = []
  for n in range(rng.randint(0, 6)):
    amount = matched_amount(rng, remaining, total)
    # A foreign invoice's voucher booked in kronor only, in full or beside a readable line.
    kronor = foreign and rng.random() < 0.25
    lines = []
    for k, part in enumerate(split(rng, amount)):
      line: dict[str, object] = {"id": f"l-{n}-{k}", "account_number": prefix_account}
      if foreign:
        rate = rng.choice([11.2, 10.95, 1.0])
        sek = round(part * rate, 2)
        line["debit_amount"] = sek if is_cash else 0.0
        line["credit_amount"] = 0.0 if is_cash else sek
        line["currency"] = currency
        sign = -1 if rng.random() < 0.1 else 1
        line["amount_in_currency"] = sign * part if rng.random() < 0.9 else str(sign * part)
        if kronor and rng.random() < 0.95:
          line["currency"] = rng.choice(["SEK", "SEK", None])
          line["amount_in_currency"] = None
      else:
        line["debit_amount"] = part if is_cash else 0.0
        line["credit_amount"] = 0.0 if is_cash else part
        line["currency"] = rng.choice(["SEK", None, None, "EUR"] if rng.random() < 0.2 else ["SEK", None])
        line["amount_in_currency"] = None
      lines.append(line)
    desc = rng.choice(DESCRIPTIONS)
    if invoice["invoice_number"] and rng.random() < 0.2:
      desc = rng.choice([f"Faktura {invoice['invoice_number']}", f"Betalning faktura nr {invoice['invoice_number']}1", f"F {invoice['invoice_number']} Acme"])
    entry_date = rng.choice(
      [
        shared_date,
        (due + timedelta(days=rng.choice([-8, -7, -6, 0, 6, 7, 8]))).isoformat(),
        (due + timedelta(days=rng.randint(-90, 90))).isoformat(),
      ]
    )
    entries.append(
      {
        "id": f"je-{n}",
        "voucher_series": rng.choice(["A", "B", None]),
        "voucher_number": rng.choice([n + 1, None]),
        "entry_date": entry_date,
        "description": desc,
        "status": "posted",
        "source_type": rng.choice([None, "manual", "bank_transaction", "invoice_paid", "opening_balance", "storno"] if rng.random() < 0.2 else [None, "manual"]),
        "fiscal_period_id": rng.choice(["fp-1", "fp-2", "fp-3"]),
        "journal_entry_lines": lines,
        "other_lines": [{"id": f"o-{n}", "account_number": rng.choice(["3001", "3001", "3001", "1510", "2018"]), "debit_amount": 0.0, "credit_amount": amount}]
        if is_cash
        else [],
      }
    )
  uses: list[dict[str, object]] = []
  for e in entries:
    if rng.random() < 0.25:
      for _ in range(rng.choice([1, 1, 2])):
        uses.append(
          {
            "journal_entry_id": e["id"],
            "invoice_id": "invoice-1" if rng.random() < 0.15 else "invoice-2",
            "amount": rng.choice([remaining, remaining * 2, total, round(rng.uniform(0.01, remaining + 1), 2), str(round(remaining / 2, 2))]),
            "currency": rng.choice([currency] * 8 + ["SEK", None, "NOK"]),
          }
        )
  periods = None
  if rng.random() < 0.95:
    periods = [
      {"id": fp, "is_closed": rng.choice([False, False, True, None]), "locked_at": rng.choice([None, None, "2026-04-01T00:00:00Z"])} for fp in ["fp-1", "fp-2", "fp-3"] if rng.random() < 0.9
    ]
  setup: dict[str, object] = {"invoice": invoice, "accounting_method": method, "entries": entries, "uses": uses, "periods": periods}
  if rng.random() < 0.3:
    setup["limit"] = rng.choice([1, 2, 3])
  if rng.random() < 0.5:
    setup["include_shared"] = True
  if rng.random() < 0.15:
    setup["named"] = True
  return [setup]


def main() -> None:
  rng = random.Random(SEED)
  record("normalizeLines", normalize_cases(rng), "sales_order_normalize_lines")
  record("roundQty", round_qty_cases(rng), "sales_order_round_qty")
  record("qtyGreater", qty_greater_cases(rng), "sales_order_qty_greater")
  record("progress", progress_cases(rng), "sales_order_progress")
  record("withInvoicedQuantities", with_invoiced_cases(rng), "sales_order_with_invoiced")
  record("pickLines", pick_cases(rng), "sales_order_pick_lines")
  record("deliveryDate", delivery_date_cases(rng), "sales_order_delivery_date")
  record("amountBand", amount_band_cases(rng), "voucher_amount_band")
  record("dateWithinDays", date_within_cases(rng), "voucher_date_within_days")
  record("voucherMatches", [voucher_case(rng) for _ in range(4000)], "voucher_matches")


if __name__ == "__main__":
  main()
