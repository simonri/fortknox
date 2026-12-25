"""Re-record the planTransactionInvoiceMatch parity fixture from Accounted (PLAN §6.2), for invoicing.api.07.

  docs/port/tools/parity/setup.sh                                            # once (not before the re-pin, FOLLOWUPS)
  python3 -I docs/port/tools/parity/record_invoicing_match_payment_plan.py   # writes the fixture below

Fixture (under invoicing/): match_payment_plan.expected.json.gz
  TS:     src/lib/invoices/match-payment-plan.ts#planTransactionInvoiceMatch (through invoicing_match_payment_plan_oracle.ts)
  Python: api.invoices.match_payment_plan.plan_transaction_invoice_match

The seeded grid covers transaction and invoice currencies (SEK, EUR, USD, NOK, null, ''), amounts with sub-öre and
half-öre tails, negative bank amounts, amount_sek present, absent or negative, exchange rates absent, zero, negative
and positive, payment dates (plain days, timestamps with offsets that cross UTC midnight, V8's rolled-over days,
unparsable text), invoice totals with and without paid_amount / remaining_amount (null remaining falls back to total -
paid), exact, short, whole-krona-rounded and overshooting payments around the 1 kr öre band and the half-öre tolerance,
the payment-day rate present, zero, missing or failing, and a named overpayment account, fee account or manual rate.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261129

CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "EUR", "USD", "NOK", None, ""]
DATES = [
  "2026-06-15",
  "2026-01-01",
  "2025-12-31",
  "2026-06-15T23:30:00+02:00",
  "2026-06-15T00:30:00-03:00",
  "2026-06-15T12:00:00Z",
  "2024-02-30",
  "2026-13-01",
  "not-a-date",
  "",
]


def money(rng: random.Random) -> float:
  kind = rng.random()
  if kind < 0.3:
    return rng.choice([100, 1000, 1250, 12500, 9999.99, 0.01, 0.5, 1.005, 2.675, 1234.565])
  if kind < 0.6:
    return rng.randint(1, 10_000_000) / 100
  return round(rng.uniform(0.01, 100_000), rng.choice([2, 3, 4]))


def rate(rng: random.Random) -> float:
  return rng.choice([11.2, 10.95, 11.4567, 0.98, 1.0, 9.12345, 11.123456]) if rng.random() < 0.6 else round(rng.uniform(0.5, 15), rng.choice([2, 4, 6]))


def case(rng: random.Random) -> list[object]:
  tx_currency = rng.choice(CURRENCIES)
  inv_currency = rng.choice(["SEK", "SEK", "EUR", "USD", "NOK"])
  total = money(rng)
  invoice: dict[str, object] = {"currency": inv_currency, "total": total}
  shape = rng.random()
  paid = 0.0
  if shape < 0.3:
    paid = round(total * rng.choice([0.1, 0.25, 0.5, 0.9]), 2)
    invoice["paid_amount"] = paid
  elif shape < 0.4:
    invoice["paid_amount"] = None
  if rng.random() < 0.5:
    invoice["remaining_amount"] = round(total - paid, 2) if rng.random() < 0.8 else None
  remaining = total - paid

  tx: dict[str, object] = {"currency": tx_currency, "date": rng.choice(DATES) if rng.random() < 0.4 else "2026-06-15"}
  # The payment, in the transaction's currency: exact, short, rounded to the krona, overshooting, or random.
  pick = rng.random()
  if pick < 0.2:
    amount = remaining
  elif pick < 0.35:
    amount = float(round(remaining))
  elif pick < 0.5:
    amount = remaining + rng.choice([-1.0, -0.99, -0.5, -0.005, 0.004, 0.005, 0.006, 0.49, 0.5, 0.99, 1.0, 1.01, 5.0])
  elif pick < 0.6:
    amount = remaining * rng.choice([0.3, 0.5, 0.999])
  else:
    amount = money(rng)
  amount = round(amount, rng.choice([2, 2, 3, 4]))
  # A zero is never negated: the recorded -0 input would reach the port as 0 (run.mjs keeps only result signs).
  if rng.random() < 0.15 and amount != 0:
    amount = -amount
  tx["amount"] = amount
  if rng.random() < 0.4:
    tx["amount_sek"] = rng.choice([None, round(abs(amount) * rate(rng), rng.choice([2, 3])), -round(abs(amount) * 11.2, 2)])
  if rng.random() < 0.5:
    tx["exchange_rate"] = rng.choice([None, 0, -1, rate(rng)])

  rates: dict[str, object] = {}
  for cur in ("EUR", "USD", "NOK"):
    r = rng.random()
    if r < 0.75:
      rates[cur] = rate(rng)
    elif r < 0.85:
      rates[cur] = 0
    elif r < 0.95:
      rates[cur] = None
    else:
      rates[cur] = "throw"

  # The caller's options: a named overpayment or fee account over an excess or a shortfall in SEK, a manual rate.
  opts: dict[str, object] = {}
  if rng.random() < 0.3:
    opts["overpaymentAccount"] = rng.choice(["2420", "3740"])
  if rng.random() < 0.3:
    opts["feeAccount"] = "6570"
  if rng.random() < 0.2:
    opts["manualExchangeRate"] = rng.choice([0, -1, rate(rng)])
  if opts and rng.random() < 0.6:
    tx["currency"] = invoice["currency"] = "SEK"
    tx["amount"] = abs(round(remaining * rng.choice([0.5, 0.9, 0.901, 0.95, 0.981, 1, 1.02]) + rng.choice([0, 0, 1, 1.25, 9.99, 10, 500, -1, -1.5]), 2)) or 1.0
  return [rates, tx, invoice, opts]


def main() -> None:
  rng = random.Random(SEED)
  cases = [case(rng) for _ in range(4000)]
  # The unit tests' anchors: a pure-SEK whole-krona settlement, a cross-currency EUR payment and the overshoot.
  cases += [
    [{"EUR": 11.2}, {"amount": 12500, "currency": "SEK", "date": "2026-06-15"}, {"currency": "SEK", "total": 12499.6}],
    [{"EUR": 11.2}, {"amount": 1120, "currency": "SEK", "date": "2026-06-15"}, {"currency": "EUR", "total": 100}],
    [{"EUR": 11.2}, {"amount": 100, "currency": "EUR", "amount_sek": 1120, "date": "2026-06-15"}, {"currency": "SEK", "total": 1120}],
    [{"EUR": 11.2}, {"amount": 12501, "currency": "SEK", "date": "2026-06-15"}, {"currency": "SEK", "total": 12500, "paid_amount": 0}],
    [{"EUR": None}, {"amount": 1120, "currency": "SEK", "date": "2026-06-15"}, {"currency": "EUR", "total": 100}],
    [{}, {"amount": 100, "currency": "EUR", "date": "2026-06-15"}, {"currency": "EUR", "total": 100}],
  ]
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "match_payment_plan.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(
      ["node", str(RUN), "parity:invoicing_match_payment_plan_oracle.ts", "planMatch", str(inputs), "--out", str(OUT / "match_payment_plan.expected.json.gz")],
      check=True,
    )


if __name__ == "__main__":
  main()
