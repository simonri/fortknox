"""Records what each register projects into the liquidity forecast (reports.api.10), the whole forecast and what arriving bank rows
realise of it (reports.api.11), against Node (reports_forecast_oracle.ts):

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_forecast.py # writes the three fixtures

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261228)
STATUSES = ["draft", "approved", "submitted", "awaiting_signature", "awaiting_second_signer", "accepted", "executed", "executed", "rejected", "cancelled"]


def amount(*, negative: float = 0.0) -> float:
  size = rng.choice([rng.randint(1, 90_000_000) / 100, rng.randint(1, 200_000), rng.randint(1, 300) / 100])
  return -size if rng.random() < negative else size


def some(most: int) -> range:
  return range(rng.randint(0, most))


def world() -> dict[str, Any]:
  today = date(2026, 1, 1) + timedelta(days=rng.randrange(720))

  def day(first: int = -40, last: int = 110) -> str:
    return (today + timedelta(days=rng.choice([0, -1, rng.randint(first, last)]))).isoformat()

  def moment() -> str:
    return f"{(today - timedelta(days=rng.randint(0, 9))).isoformat()}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:00+00:00"

  def currency() -> str:
    return rng.choice(["SEK"] * 6 + ["EUR"])

  def run(n: int) -> dict[str, Any]:
    paid = today.replace(day=25) + timedelta(days=30 * rng.randint(-2, 3))
    status = rng.choice(["draft", "review", "approved", "paid", "booked", "corrected"])
    net = 0 if status == "draft" and rng.random() < 0.5 else amount()
    pays = {"total_net": net, "total_tax": amount() if net else 0, "total_avgifter": amount() if net else 0}
    period = {"period_year": paid.year, "period_month": paid.month, "payment_date": paid.isoformat()}
    return {"id": f"run-{n}", **period, "status": status, **pays, "is_correction": False}

  def order(n: int) -> dict[str, Any]:
    purpose = rng.choice(["supplier_invoice", "skattekonto", "salary"])
    status = rng.choice(STATUSES)
    signing = {"status": rng.choice(["awaiting_signature", "signed", "accepted"]), "signing_started_at": moment()} if rng.random() < 0.7 else None
    return {
      "id": f"po-{n}",
      "purpose": purpose,
      "status": status,
      "amount": amount(),
      "currency": currency(),
      "requested_execution_date": day(),
      "supplier_invoice_id": f"si-{rng.randrange(4)}" if purpose == "supplier_invoice" else None,
      "salary_run_id": f"run-{rng.randrange(3)}" if purpose == "salary" else None,
      "cash_account_id": f"ca-{rng.randrange(4)}",
      "payee_name": "Städbolaget AB",
      "reference": str(n),
      "executed_at": moment() if status == "executed" else None,
      "matched_at": moment() if status == "executed" and rng.random() < 0.3 else None,
      "signing": signing if status != "executed" else None,
    }

  def account(n: int) -> dict[str, Any]:
    reported = rng.random() < 0.7
    return {
      "id": f"ca-{n}",
      "name": rng.choice(["Företagskonto", None]),
      "ledger_account": rng.choice(["1920", "1930", "1940", "1910", "1686"]),
      "currency": currency(),
      "balance": amount(negative=0.2) if reported else None,
      "balance_updated_at": moment() if reported and rng.random() < 0.9 else None,
      "enabled": rng.random() < 0.9,
      "kind": rng.choice(["bank", "bank", "bank", "card", None]),
    }

  def schedule(n: int) -> dict[str, Any]:
    customer = {
      "name": rng.choice(["Kund AB", None]),
      "customer_type": rng.choice(["individual", "swedish_business", "eu_business", "non_eu_business"]),
      "vat_number_validated": rng.choice([True, False, None]),
      "country": rng.choice(["SE", "DE", "US", None]),
    }

    def item() -> dict[str, Any]:
      line = {"quantity": rng.choice([1, 2, 0.5, 1.3333]), "unit_price": amount(negative=0.1), "vat_rate": rng.choice([25, 12, 6, 0, None])}
      return {"line_type": "text", "quantity": 1, "unit_price": 0, "vat_rate": None} if rng.random() < 0.2 else line

    terms = {"day_of_month": rng.randint(1, 31), "interval_months": rng.choice([1, 1, 3, 12]), "payment_terms_days": rng.choice([0, 10, 30])}
    row = {"id": f"rs-{n}", "name": f"Avtal {n}", **terms, "currency": currency(), "next_run_date": day(-10, 60)}
    return {**row, "customer": customer, "items": [item() for _ in some(4)]}

  def forecast_row(n: int) -> dict[str, Any]:
    return {
      "id": f"r-{n}",
      "expected_date": day(),
      "amount": amount(),
      "direction": rng.choice(["in", "out"]),
      "category": "rent",
      "confidence": rng.choice(["firm", "likely", "possible"]),
      "invoice_id": rng.choice([None] * 5 + ["inv-1"]),
      "supplier_invoice_id": rng.choice([None] * 5 + ["si-1"]),
      "external_source": rng.choice([None, "boom"]),
      "note": rng.choice([None, "", "Bokning vecka 47"]),
    }

  def employee(n: int) -> dict[str, Any]:
    pay = {"salary_type": rng.choice(["monthly", "monthly", "hourly"]), "monthly_salary": rng.choice([None, 31_250, 42_333.33, amount()])}
    employed = {"employment_start": rng.choice([None, day()]), "employment_end": rng.choice([None, None, day()])}
    return {"id": f"e-{n}", **pay, "employment_degree": rng.choice([100, 100, 75, 33.33, None]), **employed}

  def month(offset: int) -> str:
    index = today.year * 12 + today.month - 1 + offset
    return f"{index // 12}-{index % 12 + 1:02d}"

  receivables = [
    {"invoice_id": f"inv-{n}", "invoice_number": f"F-{n}", "due_date": day(), "outstanding_sek": rng.choice([None, amount(negative=0.2)])} for n in some(6)
  ]
  payables = [
    {"supplier_invoice_id": f"si-{n}", "supplier_invoice_number": f"L-{n}", "due_date": day(), "outstanding_sek": amount(negative=0.1)} for n in some(6)
  ]
  basis = run(99) if rng.random() < 0.5 else None
  return {
    "today": today.isoformat(),
    "weeks": rng.choice([1, 8, 13, 13, 26]),
    "now": f"{today.isoformat()}T10:00:00+00:00",
    "accounts": [account(n) for n in some(5)],
    "receivables": {"entries": [{"customer_name": "Kund AB", "invoices": receivables}]},
    "payables": {"entries": [{"supplier_name": "Städbolaget AB", "invoices": payables}], "unconverted_fx_count": rng.choice([0, 0, 2])},
    "orders": [order(n) for n in some(8)],
    "schedules": [schedule(n) for n in some(4)],
    "vatRegistered": rng.random() < 0.8,
    "rows": [forecast_row(n) for n in some(6)],
    "pastOpenRows": rng.choice([0, 0, 1, 3]),
    "runs": [run(n) for n in some(3)],
    "basisRun": basis,
    "employees": [employee(n) for n in some(4)],
    "payDay": rng.choice([None, 20, 25, 31]),
    "avgifterRate": rng.choice([None, 0.3142, 0.3142]),
    "synced": rng.random() < 0.5,
    "saldo": rng.choice([0, amount(negative=0.3)]),
    "upcoming": [
      {"due_date": day(), "amount": amount(negative=0.8), "text": rng.choice(["Debiterad preliminärskatt", "PRELIMINÄRSKATT", "Moms"])} for _ in some(4)
    ],
    "fSkattMonthly": rng.choice([None, 0, amount()]),
    "over40m": rng.random() < 0.3,
    "firstDue": rng.choice([None, None, day()]),
    "vat": [{"period": month(n - 2), "due_date": day(), "declared": amount(negative=0.3), "filed": rng.random() < 0.5, "open": False} for n in some(4)],
    "agi": [
      {
        "month": month(n - 2),
        "due_date": day(),
        "declared": rng.choice([None, None, 0, amount()]),
        "filed": rng.random() < 0.5,
        "paid": rng.random() < 0.2,
      }
      for n in range(5)
    ],
  }


SOURCES = ["payment_orders", "receivables", "payables", "salary", "tax", "recurring_invoices", "forecast_rows"]


def forecast() -> dict[str, Any]:
  """A company's whole forecast, some of its sources out of reach."""
  return {**world(), "unread": [source for source in SOURCES if rng.random() < 0.05], "weeks": rng.choice([None, 0, 1, 8, 13, 26, 40])}


def arrival() -> list[Any]:
  """Open forecast rows, the bank rows that arrived, and which of those realised a row before."""
  amounts = [rng.randint(1, 5_000_000) / 100 for _ in range(3)]
  names = ["Kvarnen", "Fastighets AB Kvarnen", "Boom", "Städbolaget AB", "AB", ""]
  texts = ["KVARNEN FASTIGHETS AB", "BOOM PAYOUT 4471", "Faktura Städbolaget", "SWISH OKÄND", "INSÄTTNING", None]

  def day() -> str:
    return (date(2026, 11, 15) + timedelta(days=rng.randint(-14, 14))).isoformat()

  def size() -> float:
    return round(rng.choice(amounts) + rng.choice([0, 0, 0, 0, 0.01]), 2)

  def bank_row(n: int) -> dict[str, Any]:
    said = {"description": rng.choice(texts), "original_description": rng.choice(texts), "merchant_name": rng.choice([None, None, *texts])}
    money = {"amount": size() * rng.choice([1, -1]), "currency": rng.choice(["SEK", "SEK", "SEK", None, "EUR"])}
    return {"id": f"tx-{n}", "date": day(), **money, **said, "is_ignored": rng.random() < 0.1}

  def row(n: int) -> dict[str, Any]:
    said = {"note": rng.choice([None, *names]), "external_source": rng.choice([None, None, "boom"])}
    return {"id": f"row-{n}", "expected_date": day(), "amount": size(), "direction": rng.choice(["in", "out"]), "currency": "SEK", **said}

  return [[row(n) for n in some(5)], [bank_row(n) for n in some(7)], rng.choice([[], [], ["tx-0"]])]


def record(export: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    oracle = ["parity:reports_forecast_oracle.ts", export, str(inputs)]
    subprocess.run(["node", str(HERE / "run.mjs"), *oracle, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  record("forecastAdapters", [[world()] for _ in range(400)], "forecast_adapters")
  record("cashForecast", [[forecast()] for _ in range(200)], "cash_forecast")
  record("realisations", [arrival() for _ in range(600)], "forecast_realisations")


if __name__ == "__main__":
  main()
