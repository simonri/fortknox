"""Re-record the invoicing.api.03 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api03.py  # writes the fixtures below

| Fixture (under invoicing/)                     | TS                                                                      | Python                                                              |
| ---------------------------------------------- | ----------------------------------------------------------------------- | ------------------------------------------------------------------- |
| plan_supplier_bank_match.expected.json.gz      | src/lib/invoices/apply-supplier-payment.ts#planSupplierBankMatch        | api.invoices.apply_supplier_payment.plan_supplier_bank_match        |
| batch_allocation_preview.expected.json.gz      | src/lib/invoices/batch-allocation-preview.ts#buildBatchAllocationPreview | api.invoices.batch_allocation_preview.build_batch_allocation_preview |

The bank matches are seeded around the bands the plan draws: exact, short and over payments by öre, by just under and
exactly one krona and by fees up to and past RESIDUAL_MAX_AMOUNT, part-paid invoices with and without a stored
remaining, SEK and foreign invoices with and without a booking rate, SEK and foreign bank rows with and without
amount_sek, booked and never-booked invoices under both accounting methods, with and without the payment-day rate and
what 244x carries. The batches mix allocation orders,
öre and krona residuals, cross-currency rows with usable and unusable rates, missing invoice rows, totals off by more
than the RPC's tolerance and mixed or empty batches (recorded as the throw).
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261124

TOTALS = [1000, 1234.44, 11231.25, 5000, 0.4, 1739.43, 100, 9999.99, 250.5, 12500]
CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "USD"]
RATES = [None, 11, 11.055, 0, 10.987654, 9.5, -1]


def supplier_match(rng: random.Random) -> list[object]:
  total = rng.choice(TOTALS) if rng.random() < 0.6 else rng.randint(1, 5_000_000) / 100
  paid = rng.choice([0, 0, 0, None, round(total * rng.choice([0.25, 0.5]), 2), 0.4])
  stored_remaining = rng.random() < 0.8
  remaining = round(total - (paid or 0), 2) if stored_remaining else None
  invoice_currency = rng.choice(CURRENCIES)
  rate = None if invoice_currency == "SEK" and rng.random() < 0.8 else rng.choice(RATES)
  due = remaining if remaining is not None else total - (paid or 0)
  delta = rng.choice([0, 0, -0.44, 0.56, -0.99, 0.99, 1, -1, 10, 113.77, -500, 4999, 5001, 6000, 0.004, -0.004])
  same = rng.random() < 0.7
  tx_currency = invoice_currency if same else rng.choice(["SEK", "EUR", "USD"])
  amount = round(due + delta, 2) if same else round(due * rng.choice([10.5, 11, 11.3, 0.09]), 2)
  if amount <= 0:
    amount = rng.choice([1, 0.5, 100])
  if rng.random() < 0.08:
    amount = round(rng.uniform(0.01, 50000), 2)
  amount_sek = None if tx_currency == "SEK" or rng.random() < 0.3 else -round(amount * rng.choice([10.5, 11, 11.077, 9.9]), 2)
  return [
    {
      "invoice": {
        "total": total,
        "paid_amount": paid,
        "remaining_amount": remaining,
        "currency": invoice_currency,
        "exchange_rate": rate,
        "registration_journal_entry_id": rng.choice(["je-registration", None]),
      },
      "transaction": {"amount": -amount, "currency": tx_currency, "amount_sek": amount_sek},
      "accountingMethod": rng.choice(["accrual", "cash", None, "", "cash"]),
    }
  ]


def batch(rng: random.Random, k: int) -> list[object]:
  is_customer = rng.random() < 0.5
  kind = "customer_invoice" if is_customer else "supplier_invoice"
  key = "invoice_id" if is_customer else "supplier_invoice_id"
  n = rng.choice([1, 1, 2, 3, 5])
  allocations = []
  invoices: dict[str, object] = {}
  tx_currency = "SEK" if rng.random() < 0.9 else "EUR"
  for i in range(n):
    invoice_id = f"{rng.choice('0123456789abcdef')}{rng.randint(0, 16**7):07x}-0000-4000-8000-{k:06d}{i:06d}"
    remaining = rng.choice([1000, 1250.4, 1249.6, 62500, 25750, 999.99, 0.6]) if rng.random() < 0.6 else rng.randint(1, 10_000_000) / 100
    currency = tx_currency if rng.random() < 0.75 else rng.choice(["EUR", "USD", None])
    rate = rng.choice([11.2, 10.95, None, 0, 100000, 9.87654]) if currency and currency != tx_currency else None
    if currency and currency != tx_currency and rate and 0 < rate < 100000:
      amount = round(remaining * rate + rng.choice([0, 200, -150, 0.004, -0.37]), 2)
    else:
      amount = round(remaining + rng.choice([0, 0, -0.4, 0.4, -0.99, 1, -1, 5, 0.6]), 2)
    if amount <= 0:
      amount = remaining
    allocations.append({"kind": kind, key: invoice_id, "amount": amount})
    if rng.random() < 0.9:
      invoices[invoice_id] = {
        "currency": currency,
        "exchange_rate": rate,
        "remaining_amount": remaining if rng.random() < 0.85 else None,
        "total": remaining if rng.random() < 0.9 else None,
      }
  total = sum(a["amount"] for a in allocations)  # type: ignore[misc]
  tx_abs = round(total, 2) if rng.random() < 0.9 else round(total + rng.choice([0.01, -5, 0.004]), 2)
  if rng.random() < 0.03:
    allocations.append({"kind": "supplier_invoice" if is_customer else "customer_invoice", "invoice_id": "x", "amount": 1})
  if rng.random() < 0.02:
    allocations = []
  date_ = rng.choice(["2026-07-31T00:00:00+00:00", "2026-08-05", "2025-12-31T23:59:59Z"])
  return [
    {
      "transaction": {"amount": tx_abs if is_customer else -tx_abs, "currency": tx_currency, "date": date_},
      "bankAccount": rng.choice(["1930", "1931", "1940"]),
      "allocations": allocations,
      "invoices": invoices,
    }
  ]


def with_ledger_facts(rng: random.Random, args: list[object]) -> list[object]:
  """The payment-day rate and what 244x carries, on half of the cases: near the booking rate, near what a cross-currency
  row states, and off. Drawn from a generator of its own, so the batches below keep their seeds."""
  params = args[0]
  assert isinstance(params, dict)
  if rng.random() < 0.5:
    return args
  invoice, transaction = params["invoice"], params["transaction"]
  remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"] - (invoice["paid_amount"] or 0)
  sek = -transaction["amount"] if transaction["currency"] == "SEK" else abs(transaction["amount_sek"] or 0)
  implied = sek / remaining if remaining > 0 and sek else 11
  rate = rng.choice([None, 0, 10.9455, round(implied, 4), round(implied * 1.015, 4), round(implied * 0.93, 4), round(implied * 1.4, 4)])
  carried = rng.choice([None, round(remaining * (invoice["exchange_rate"] or 11), 2), round(remaining * 11, 2) + 0.01, round(remaining * 10.5, 2), 0])
  return [{**params, "paymentRate": rate, "carriedSek": carried}]


def record(module: str, export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz"), "--conditions", "react-server"], check=True)


def main() -> None:
  rng = random.Random(SEED)
  facts = random.Random(SEED + 1)
  OUT.mkdir(exist_ok=True)
  record("src/lib/invoices/apply-supplier-payment.ts", "planSupplierBankMatch", [with_ledger_facts(facts, supplier_match(rng)) for _ in range(4000)], "plan_supplier_bank_match")
  record("src/lib/invoices/batch-allocation-preview.ts", "buildBatchAllocationPreview", [batch(rng, k) for k in range(2000)], "batch_allocation_preview")


if __name__ == "__main__":
  main()
