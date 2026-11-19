"""Re-record banking.api.02's parity fixtures from Accounted (PLAN §6.2, the customer-invoice match routes' money math).

  docs/port/tools/parity/setup.sh                                        # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_match_invoice.py        # writes the *.expected.json.gz files

Covers, through banking_match_invoice_oracle.ts (the route bodies' own statements past their reads):
- the preview of GET /transactions/{id}/match-invoice/preview over a seeded grid of transaction and invoice
  currencies, amounts, amount_sek / exchange_rate (missing on a foreign row too), Riksbanken answers (none, zero, a
  rate), remaining / paid / total balances around the öre band, booked and never-booked invoices, both accounting
  methods, entity types, payment accounts and dimension bags: fx_conversion (paid_in_invoice_currency), new_remaining
  and is_fully_paid (ORE_ROUNDING_SETTLEMENT_MAX), the cash-partial refusal, entry_type and the lines;
- the POST's FX conversion (txAbsSek through resolveSekAmount, paidInInvoiceCurrency at a rate);
- the POST's custom-lines balance check (INVOICE_PAID_LINES_UNBALANCED's totals).
The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
ORACLE = "parity:banking_match_invoice_oracle.ts"
SEED = 20261117

FORMS = ["enskild_firma", "aktiebolag", "handelsbolag"]
CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "USD"]
BAGS = [None, {}, {"6": "P1"}, {"1": "KS1", "6": "P2"}]


def _money(rng: random.Random) -> float:
  kind = rng.randrange(5)
  if kind == 0:
    return float(rng.randint(1, 50000))
  if kind == 1:
    return rng.randint(1, 10**6) / 100
  if kind == 2:
    return rng.choice((10.005, 0.5, 33.33, 1234.56, 987.65, 1.005, 2.675, 99.995, 11231.25))
  if kind == 3:
    return rng.randint(1, 10**5) / 1000
  return float(rng.randint(100, 20000))


def _tx(rng: random.Random, invoice_total: float) -> dict[str, object]:
  currency = rng.choice(CURRENCIES)
  shape = rng.randrange(4)
  if shape == 0:
    amount = invoice_total  # pays the invoice exactly
  elif shape == 1:
    amount = round(invoice_total + rng.choice((-0.44, 0.56, -0.25, 0.75, -1, 1, -0.5, 0.5)), 2)  # around the öre band
  elif shape == 2:
    amount = round(invoice_total * rng.choice((0.25, 0.5, 0.9999)), 2)  # partial
  else:
    amount = _money(rng)
  amount = abs(amount) or 1.0
  foreign = currency != "SEK"
  return {
    "id": "11111111-1111-4111-8111-111111111111",
    "date": rng.choice(("2026-05-30", "2026-01-02")),
    "amount": amount,
    "amount_sek": (None if rng.random() < 0.5 else round(amount * rng.choice((11.4967, 10.4, 9.21)), 2)) if foreign else rng.choice((None, None, amount)),
    "currency": currency,
    "exchange_rate": (rng.choice((None, None, 11.4967, 10, 0)) if foreign else rng.choice((None, None, 1))),
    "cash_account_id": None,
  }


def _invoice(rng: random.Random) -> dict[str, object]:
  currency = rng.choice(CURRENCIES)
  total = _money(rng)
  paid = rng.choice((None, 0, 0, round(total / 3, 2)))
  remaining = rng.choice((None, total, round(total - (paid or 0), 2), round(total - (paid or 0), 2), round(total + rng.choice((0.25, -0.44, 0.5)), 2)))
  vat_rate = rng.choice((25, 12, 6, 0))
  subtotal = round(total / (1 + vat_rate / 100), 2)
  vat = round(total - subtotal, 2)
  invoice: dict[str, object] = {
    "id": "22222222-2222-4222-8222-222222222222",
    "invoice_number": rng.choice(("1001", "F-2024001", None)),
    "currency": currency,
    "exchange_rate": (rng.choice((None, 11.3, 11.6, 0, 10)) if currency != "SEK" else rng.choice((None, None, 1))),
    "total": total,
    "subtotal": subtotal,
    "vat_amount": vat,
    "vat_rate": vat_rate,
    "vat_treatment": rng.choice(("standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge")),
    "paid_amount": paid,
    "remaining_amount": remaining,
    "status": rng.choice(("sent", "partially_paid", "overdue")),
    "journal_entry_id": rng.choice((None, "33333333-3333-4333-8333-333333333333")),
    "customer": rng.choice((None, {"name": "Kund AB"}, {"name": None})),
    "items": [
      {
        "id": "item-1",
        "sort_order": 0,
        "description": "Konsulttjänst",
        "quantity": 1,
        "unit_price": subtotal,
        "line_total": subtotal,
        "vat_rate": vat_rate,
        "vat_amount": vat,
      }
    ]
    if rng.random() < 0.8
    else [],
  }
  bag = rng.choice(BAGS)
  if bag is not None:
    invoice["default_dimensions"] = bag
  return invoice


def _rate_info(rng: random.Random) -> dict[str, object] | None:
  return rng.choice((None, {"rate": 0, "date": "2026-05-29"}, {"rate": 11.4967, "date": "2026-05-29"}, {"rate": 10.45, "date": "2026-05-30"}, {"rate": 9.2134, "date": "2026-05-28"}))


def _custom_lines(rng: random.Random) -> list[dict[str, object]]:
  amount = _money(rng)
  shape = rng.randrange(5)
  if shape == 0:
    return [{"debit_amount": amount, "credit_amount": 0}, {"debit_amount": 0, "credit_amount": amount}]
  if shape == 1:  # split credits whose float sum drifts
    a = round(amount * 0.3, 2)
    return [{"debit_amount": amount, "credit_amount": 0}, {"debit_amount": 0, "credit_amount": a}, {"debit_amount": 0, "credit_amount": round(amount - a, 2)}]
  if shape == 2:  # off by a cent or a half-öre
    return [{"debit_amount": amount, "credit_amount": 0}, {"debit_amount": 0, "credit_amount": round(amount + rng.choice((0.01, -0.01, 0.005, 0.004)), 3)}]
  if shape == 3:  # nothing debited
    return [{"debit_amount": 0, "credit_amount": 0}, {"debit_amount": 0, "credit_amount": 0}]
  return [{"debit_amount": 0.1, "credit_amount": 0}, {"debit_amount": 0.2, "credit_amount": 0}, {"debit_amount": 0, "credit_amount": 0.3}]


def record(export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  preview_cases = []
  for _ in range(1200):
    invoice = _invoice(rng)
    remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"]
    tx = _tx(rng, float(remaining))  # type: ignore[arg-type]
    preview_cases.append([tx, invoice, rng.choice(("accrual", "cash")), rng.choice(FORMS), rng.choice(("1930", "1940")), _rate_info(rng)])
  record("preview", preview_cases, "match_invoice_preview.expected.json.gz")
  record(
    "postFx",
    [[_tx(rng, _money(rng)), rng.choice((11.4967, 10.45, 9.2134, 0.0915, 1, 123.456))] for _ in range(400)],
    "match_invoice_post_fx.expected.json.gz",
  )
  record("customLinesCheck", [[_custom_lines(rng)] for _ in range(400)], "match_invoice_custom_lines.expected.json.gz")


if __name__ == "__main__":
  main()
