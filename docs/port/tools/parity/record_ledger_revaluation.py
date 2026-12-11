"""Record the currency-revaluation parity fixtures from Accounted (ledger.api.07, PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_ledger_revaluation.py

| Fixture (under ledger/)                   | TS                                                                  | Python                                              |
| ----------------------------------------- | ------------------------------------------------------------------- | --------------------------------------------------- |
| fx_exposure_scope.expected.json.gz        | src/lib/bookkeeping/currency-revaluation.ts#fxExposureScope         | api.currency.revaluation.fx_exposure_scope          |
| currency_revaluation_preview.expected.json.gz | revaluation_oracle.ts#previewFromTables (previewCurrencyRevaluation over in-memory tables) | api.currency.revaluation.preview_currency_revaluation |

The preview cases are seeded random reskontras: open receivables and payables in six currencies with 2-decimal
amounts, 4-decimal original and closing rates, partial payments dated either side of balansdagen, paid_at, missing
original rates, missing closing rates, booked and unbooked rows under each FX exposure scope. Every row already passes
the population filter (open or historically paid status, non-SEK, invoice documents, dated on or before balansdagen,
historical closing dates only), and rows come in id order, so the double and the SQL fetch serve the same rows; the
filter itself is covered by the database cases in tests/ledger/test_currency_revaluation.py.

Deterministic: a re-record against the same Accounted commit reproduces both files byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
LEDGER = ROOT / "services/api/src/api/tests/parity/ledger"
COMPANY = "company-1"
CURRENCIES = ["EUR", "USD", "GBP", "NOK", "DKK", "CHF"]
CLOSING_DATES = ["2024-12-31", "2023-12-31", "2024-06-30", "2025-08-31"]


def run(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  # react-server: the module at f55bc8614 reaches server-only through the posting port.
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True, env=dict(os.environ))


def money(rng: random.Random, top: float) -> float:
  return round(rng.uniform(0.01, top), 2)


def rate(rng: random.Random) -> float:
  return round(rng.uniform(0.05, 15), 4)


def day_before(rng: random.Random, closing: str, spread: int = 400) -> str:
  from datetime import date, timedelta

  return (date.fromisoformat(closing) - timedelta(days=rng.randint(0, spread))).isoformat()


def day_around(rng: random.Random, closing: str) -> str:
  from datetime import date, timedelta

  return (date.fromisoformat(closing) + timedelta(days=rng.randint(-120, 120))).isoformat()


def new_id(rng: random.Random) -> str:
  return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def case(rng: random.Random) -> list[object]:
  closing = rng.choice(CLOSING_DATES)
  currencies = rng.sample(CURRENCIES, rng.randint(1, 4))
  tables: dict[str, list[dict[str, object]]] = {
    "invoices": [],
    "supplier_invoices": [],
    "company_settings": [],
    "invoice_payments": [],
    "supplier_invoice_payments": [],
    "exchange_rates": [],
  }

  def payments(table: str, column: str, invoice_id: str, total: float) -> None:
    for _ in range(rng.choice([0, 0, 1, 1, 2, 3])):
      tables[table].append(
        {"id": new_id(rng), "company_id": COMPANY, column: invoice_id, "amount": money(rng, max(total / 2, 0.02)), "payment_date": day_around(rng, closing)}
      )

  for n in range(rng.randint(0, 6)):
    total = money(rng, rng.choice([100, 5000, 250000]))
    paid = rng.choice([None, 0, money(rng, total), total, round(total + 10, 2)])
    invoice_id = new_id(rng)
    tables["invoices"].append(
      {
        "id": invoice_id,
        "company_id": COMPANY,
        "document_type": "invoice",
        "invoice_number": rng.choice([f"F-{1000 + n}", None]),
        "invoice_date": day_before(rng, closing),
        "status": rng.choice(["sent", "overdue", "partially_paid", "paid"]),
        "currency": rng.choice(currencies),
        "exchange_rate": None if rng.random() < 0.1 else rate(rng),
        "total": total,
        "paid_amount": paid,
        "paid_at": rng.choice([None, None, f"{day_around(rng, closing)}T10:15:00+00:00"]),
        "journal_entry_id": rng.choice([None, "je-1"]),
      }
    )
    payments("invoice_payments", "invoice_id", invoice_id, total)

  for n in range(rng.randint(0, 6)):
    total = money(rng, rng.choice([100, 5000, 250000]))
    invoice_id = new_id(rng)
    tables["supplier_invoices"].append(
      {
        "id": invoice_id,
        "company_id": COMPANY,
        "supplier_invoice_number": f"LF-{2000 + n}",
        "invoice_date": day_before(rng, closing),
        "status": rng.choice(["registered", "approved", "overdue", "partially_paid", "paid"]),
        "currency": rng.choice(currencies),
        "exchange_rate": None if rng.random() < 0.1 else rate(rng),
        "total": total,
        "remaining_amount": rng.choice([0, money(rng, total), total]),
        "paid_at": rng.choice([None, None, f"{day_around(rng, closing)}T08:00:00+00:00"]),
        "registration_journal_entry_id": rng.choice([None, "je-2"]),
      }
    )
    payments("supplier_invoice_payments", "supplier_invoice_id", invoice_id, total)

  settings = rng.choice(
    [
      None,
      {"accounting_method": "accrual", "defer_invoice_booking": False},
      {"accounting_method": "accrual", "defer_invoice_booking": True},
      {"accounting_method": "cash", "defer_invoice_booking": False},
    ]
  )
  if settings is not None:
    tables["company_settings"].append({"company_id": COMPANY, **settings})

  for currency in currencies:
    if rng.random() < 0.85:
      tables["exchange_rates"].append({"currency": currency, "rate_date": closing, "rate": rate(rng), "observation_date": closing})

  for table in ("invoices", "supplier_invoices", "invoice_payments", "supplier_invoice_payments"):
    tables[table].sort(key=lambda row: str(row["id"]))
  return [tables, COMPANY, closing]


def main() -> None:
  LEDGER.mkdir(parents=True, exist_ok=True)
  rng = random.Random(20261116)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    methods = [None, "accrual", "cash", ""]
    defers = [None, False, True]
    scope_cases: list[list[object]] = [[None]]
    scope_cases += [[{k: v for k, v in (("accounting_method", m), ("defer_invoice_booking", d)) if v is not None}] for m in methods for d in defers]
    run("src/lib/bookkeeping/currency-revaluation.ts", "fxExposureScope", scope_cases, LEDGER / "fx_exposure_scope.expected.json.gz", t)
    run("parity:revaluation_oracle.ts", "previewFromTables", [case(rng) for _ in range(400)], LEDGER / "currency_revaluation_preview.expected.json.gz", t)


if __name__ == "__main__":
  main()
