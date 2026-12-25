"""Re-record the invoicing.api.03 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api03.py  # writes the four fixtures below

| Fixture (under invoicing/)                     | TS                                                                      | Python                                                              |
| ---------------------------------------------- | ----------------------------------------------------------------------- | ------------------------------------------------------------------- |
| plan_supplier_bank_match.expected.json.gz      | src/lib/invoices/apply-supplier-payment.ts#planSupplierBankMatch        | api.invoices.apply_supplier_payment.plan_supplier_bank_match        |
| batch_allocation_preview.expected.json.gz      | src/lib/invoices/batch-allocation-preview.ts#buildBatchAllocationPreview | api.invoices.batch_allocation_preview.build_batch_allocation_preview |
| invoice_payment_backfill.expected.json.gz      | src/lib/invoices/backfill-invoice-payment-rows.ts#planInvoicePaymentBackfill | api.invoices.backfill_invoice_payment_rows.plan_invoice_payment_backfill |
| settlement_sek_from_lines.expected.json.gz     | src/lib/invoices/backfill-invoice-payment-rows.ts#settlementSekFromLines | api.invoices.backfill_invoice_payment_rows.settlement_sek_from_lines |

The bank matches are seeded around the bands the plan draws: exact, short and over payments by öre, by just under and
exactly one krona and by fees up to and past RESIDUAL_MAX_AMOUNT, part-paid invoices with and without a stored
remaining, SEK and foreign invoices with and without a booking rate, SEK and foreign bank rows with and without
amount_sek, with and without a payment-day rate and a ledger figure for 244x, booked and never-booked invoices under both
accounting methods. The batches mix allocation orders,
öre and krona residuals, cross-currency rows with usable and unusable rates, missing invoice rows, totals off by more
than the RPC's tolerance and mixed or empty batches (recorded as the throw). The backfill plans cover every skip reason.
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


def supplier_match(rng: random.Random, fx_rng: random.Random) -> list[object]:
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
  fx: dict[str, float | None] = {}
  if fx_rng.random() < 0.7:
    fx["paymentRate"] = fx_rng.choice([None, 10.5, 11, 11.077, 9.9, 0])
  if fx_rng.random() < 0.6:
    fx["carriedSek"] = fx_rng.choice([None, 0, round(due * fx_rng.choice([10.5, 11, 11.055]) + fx_rng.choice([0, 0.01, -0.01]), 2)])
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
      **fx,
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


def backfill(rng: random.Random) -> list[object]:
  paid = rng.choice([12500, 5000, 1000, 0, None, 9999.995, -10, 0.004])
  currency = rng.choice(["SEK", "SEK", None, "EUR"])
  rate = rng.choice([None, 11.5, 0]) if currency == "EUR" else None
  invoice = {
    "id": "inv-1",
    "company_id": "co-1",
    "user_id": "user-1",
    "invoice_number": "001",
    "status": rng.choice(["paid", "partially_paid", "sent", "paid"]),
    "document_type": rng.choice(["invoice", None, "invoice", "proforma"]),
    "currency": currency,
    "exchange_rate": rate,
    "paid_amount": paid,
    "paid_at": "2026-08-28T12:00:00+00:00",
  }
  base_sek = (paid or 0) * (rate or 1)
  vouchers = []
  for j in range(rng.choice([0, 1, 1, 1, 2, 3])):
    voucher: dict[str, object] = {
      "id": f"je-{j}",
      "source_id": rng.choice(["inv-1", "inv-1", "inv-1", "inv-2", None]),
      "source_type": rng.choice(["invoice_paid", "invoice_cash_payment", "invoice_created"]),
      "status": rng.choice(["posted", "posted", "reversed", "draft"]),
      "entry_date": rng.choice(["2026-08-28", "2025-12-30", "2026-01-01"]),
    }
    choice = rng.random()
    if choice < 0.8:
      voucher["settlement_sek"] = round(base_sek + rng.choice([0, 0, 0.4, -0.5, 0.51, -0.51, 100, base_sek * 0.009, base_sek * 0.011]), 2)
    elif choice < 0.9:
      voucher["settlement_sek"] = None
    vouchers.append(voucher)
  count = rng.choice([0, 0, 0, 1, 2])
  existing = {"count": count, "sum": 0 if count == 0 else rng.choice([paid or 0, (paid or 0) - 0.004, (paid or 0) - 100, (paid or 0) + 1])}
  return [invoice, vouchers, existing]


def lines(rng: random.Random) -> list[object]:
  accounts = ["1510", "1930", "1931", "1686", "1513", "3001", "2611", "3740", "19", "1510 "]
  out = []
  for _ in range(rng.choice([0, 1, 2, 3, 4])):
    amount = rng.choice([12500, 0.4, 1250, 17500, 0, 0.1, 0.2]) if rng.random() < 0.6 else rng.randint(1, 10_000_000) / 100
    debit = rng.random() < 0.5
    out.append(
      {
        "account_number": rng.choice(accounts),
        "debit_amount": amount if debit else rng.choice([0, None]),
        "credit_amount": rng.choice([0, None]) if debit else amount,
      }
    )
  return [out]


def record(module: str, export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    out = OUT / f"{out_name}.expected.json.gz"
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


def main() -> None:
  rng, fx_rng = random.Random(SEED), random.Random(SEED + 1)
  OUT.mkdir(exist_ok=True)
  record("src/lib/invoices/apply-supplier-payment.ts", "planSupplierBankMatch", [supplier_match(rng, fx_rng) for _ in range(4000)], "plan_supplier_bank_match")
  record("src/lib/invoices/batch-allocation-preview.ts", "buildBatchAllocationPreview", [batch(rng, k) for k in range(2000)], "batch_allocation_preview")
  record("src/lib/invoices/backfill-invoice-payment-rows.ts", "planInvoicePaymentBackfill", [backfill(rng) for _ in range(2000)], "invoice_payment_backfill")
  record("src/lib/invoices/backfill-invoice-payment-rows.ts", "settlementSekFromLines", [lines(rng) for _ in range(1500)], "settlement_sek_from_lines")


if __name__ == "__main__":
  main()
