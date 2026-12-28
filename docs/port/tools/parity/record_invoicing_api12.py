"""Re-record the invoicing.api.12 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api12.py  # writes the fixture below

Fixture (under invoicing/): supplier_invoice_match.expected.json.gz
  TS:     src/lib/invoices/supplier-invoice-matching.ts#findSupplierInvoiceMatch (through
          invoicing_supplier_matching_oracle.ts, the matched invoice reduced to its id)
  Python: api.invoices.supplier_invoice_matching.find_supplier_invoice_match

Seeded bank rows against pools of zero to four supplier invoices: every status, remaining amounts of 0, -1, null (the
total falls in) and part-paid; payment references with spaces, dashes, letters and non-ASCII digits; exact amounts
and amounts on either side of the 0.005 and 5.00 bounds as doubles; SEK, EUR and NOK on either side, with and without
amount_sek, total_sek (pro-rated) and exchange rates (0, negative, null), and null or lower-case currencies; dates on
and around the [invoice_date - 5, due_date + 5] window edges, one date missing, unparsable dates and an empty window;
supplier bankgiro/plusgiro in the description (formatted, digit-less) and supplier names with short words,
punctuation, åäöé and other non-ASCII letters; two same-amount invoices in-window (ambiguous). Recorded against the
pinned copy (f55bc8614), with the bank's counterparty account, valid giros (999-0003, 9900077) in the text, on the card
and stated by the invoice, and Bankgirot's settlement through the company's own giro.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 2026112312

NAMES = [
  "Kontorsbolaget AB",
  "AB",
  "Öst & Väst Bygg AB",
  "Café Élan",
  "El-Proffs i Sverige",
  "Ünal Ltd",
  "RosholmDell Advokatbyrå AB",
  "Ω Systems",
  "IKEA",
  None,
]
DESCRIPTIONS = [
  "Betalning BG 1234567 Kontorsbolaget",
  "Kontorsbolaget faktura",
  "Bankgiro inbetalning",
  "ÖST & VÄST BYGG",
  "cafe elan",
  "Café Élan kort",
  "LB 987654-3",
  "rosholmdell advo bg 0000007746514",
  "El-proffs",
  "ünal ltd",
  "ikea",
  "BG 999-0003",
  "LBE 999-0003",
  "OCR 91234567890",
  "PG 9900077",
  "",
  None,
]
GIROS = ["123-4567", "1234567", "987654-3", "7746514", "BG", "", None, "5050-1055", "999-0003", "9990003", "0000009990003", "990007-7"]
COUNTERPARTY_ACCOUNTS = [None, None, None, "999-0003", "0009990003", "990007-7", "SE3550000000054910000003", "123-4567"]
REFERENCES = ["731001234567890", "73100 12345 67890", "7310-0123-4567-890", "OCR 12345", "abc", "١٢٣٤٥", "12345", "", None]
CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "eur", "NOK", None]
STATUSES = ["registered"] * 6 + ["approved"] * 3 + ["paid", "partially_paid", "overdue", "draft"]


def iso(d: date) -> str:
  return d.isoformat()


def amount_near(rng: random.Random, base: float) -> float:
  delta = rng.choice([0] * 12 + [0.001, -0.001, 0.004, -0.004, 0.005, -0.005, 0.006, 0.01, -0.01, 1, -1, 4.99, 5, -5, 5.01, -5.01, 7, rng.uniform(-6, 6)])
  return round(base + delta, rng.choice([2, 2, 2, 3]))


def invoice(rng: random.Random, n: int, base: float, anchor: date) -> dict[str, object]:
  total = rng.choice([base] * 8 + [round(base * rng.choice([1.25, 0.8, 2]), 2), rng.randint(1, 100_000) / 100])
  inv_date = anchor + timedelta(days=rng.randint(-50, 10))
  due = inv_date + timedelta(days=rng.choice([0, 10, 30, 30, 45]))
  remaining = rng.choice([total] * 6 + [None, None, 0, -1, round(total * 0.6, 2)])
  currency = rng.choice(CURRENCIES) if rng.random() < 0.4 else "SEK"
  invoice_date: object = iso(inv_date)
  due_date: object = iso(due)
  roll = rng.random()
  if roll < 0.08:
    invoice_date = None
  elif roll < 0.16:
    due_date = None
  elif roll < 0.19:
    invoice_date = rng.choice(["", "not-a-date", "2026-13-01", "2026-02-30"])
  elif roll < 0.22:
    due_date = rng.choice(["", "not-a-date", "2026-02-30"])
  elif roll < 0.25:
    invoice_date = iso(due + timedelta(days=20))  # start after end: an empty window
  supplier = None
  if rng.random() < 0.85:
    supplier = {"name": rng.choice(NAMES), "bankgiro": rng.choice(GIROS), "plusgiro": rng.choice(GIROS)}
  return {
    "id": f"inv-{n}",
    "status": rng.choice(STATUSES),
    "currency": currency if currency is not None else "SEK",
    "total": total,
    "total_sek": rng.choice([None, None, round(total * 11.5, 2), round(total * 0.95, 2)]),
    "exchange_rate": rng.choice([None, None, 11.5, 11.4321, 0, -1, 0.95]),
    "remaining_amount": remaining,
    "invoice_date": invoice_date,
    "due_date": due_date,
    "payment_reference": rng.choice(REFERENCES) if rng.random() < 0.3 else None,
    "payee_bankgiro": rng.choice(GIROS) if rng.random() < 0.2 else None,
    "payee_plusgiro": rng.choice(GIROS) if rng.random() < 0.2 else None,
    "supplier": supplier,
  }


def case(rng: random.Random) -> list[object]:
  anchor = date(2026, 6, 1) + timedelta(days=rng.randint(-200, 200))
  base = rng.choice([1000, 10000, 29890, 0.01, 999.99, 11500, 6900]) if rng.random() < 0.4 else rng.randint(1, 5_000_000) / 100
  pool_size = rng.choice([0, 1, 1, 2, 2, 3, 4])
  invoices = [invoice(rng, n, base, anchor) for n in range(pool_size)]
  if pool_size >= 2 and rng.random() < 0.3:
    # Same amount and window on two invoices: the ambiguous Pass-3 winner.
    invoices[1] = {**invoices[0], "id": "inv-twin", "payment_reference": None, "supplier": None}
  tx_amount = -amount_near(rng, base) if rng.random() < 0.9 else rng.choice([0, amount_near(rng, base)])
  tx: dict[str, object] = {
    "id": "tx",
    "amount": tx_amount,
    "currency": rng.choice(CURRENCIES) if rng.random() < 0.4 else "SEK",
    "amount_sek": rng.choice([None, None, round(tx_amount * 11.5, 2), round(tx_amount * 0.95, 2)]),
    "exchange_rate": rng.choice([None, None, 11.5, 0.95, 0]),
    "date": iso(anchor + timedelta(days=rng.choice([-20, -10, -1, -56, -55, -36, -35, -34, -6, -5, -4, 0, 4, 5, 6, 30, 35, 36, rng.randint(-80, 80)]))),
    "description": rng.choice(DESCRIPTIONS),
    "counterparty_account": rng.choice(COUNTERPARTY_ACCOUNTS),
    "reference": rng.choice(REFERENCES) if rng.random() < 0.3 else None,
  }
  if rng.random() < 0.02:
    tx["date"] = rng.choice(["", "not-a-date"])
  return [tx, invoices]


def record(module: str, export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(SEED)
  cases = [case(rng) for _ in range(5000)]
  record("parity:invoicing_supplier_matching_oracle.ts", "supplierMatch", cases, "supplier_invoice_match")


if __name__ == "__main__":
  main()
