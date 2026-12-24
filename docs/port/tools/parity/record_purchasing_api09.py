"""Re-record the purchasing.api.09 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api09.py         # writes the *.expected.json.gz files

lib/supplier-invoices/duplicate-sentences.ts (through purchasing_api09_oracle.ts): reusedReferenceText, and with it
paymentSentence, in both locales over every payment state, with and without a number, a verifikat and a twin, over
currencies, öresavrundning, and dates that are not dates.

lib/supplier-invoices/limited-deduction.ts: bookLimitedDeduction and deductStagedLines over amounts (credit rows and half öre
among them), rates, shares outside 0 to 1, moms an öre off amount x sats, and shares for lines that are not there.
"""

import itertools
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"

_PAYMENTS: list[dict[str, Any]] = [
  {"state": "paid", "paid_at": "2026-10-28"},
  {"state": "paid", "paid_at": "2026-10-28T23:30:00+00:00"},
  {"state": "paid", "paid_at": "not a date"},
  {"state": "paid", "paid_at": None},
  {"state": "in_payment"},
  {"state": "partially_paid", "paid_amount": 1000},
  {"state": "partially_paid", "paid_amount": 0.5},
  {"state": "unpaid"},
]
_NUMBERS = ["1001", "F {x} 'q' <b>", "", None]
_VOUCHERS = [None, {"journal_entry_id": "je-1", "label": "A71"}]
_AMOUNTS: list[tuple[float, str, bool | None]] = [
  (1250, "SEK", None),
  (1234567.56, "SEK", True),
  (1234.56, "SEK", False),
  (99.5, "EUR", True),
  (-10.1, "USD", None),
]


def cases() -> list[list[Any]]:
  out: list[list[Any]] = []
  for payment, number, voucher, (total, currency, rounding), locale in itertools.product(_PAYMENTS, _NUMBERS, _VOUCHERS, _AMOUNTS, ("sv", "en")):
    invoice = {
      "id": "si-1",
      "supplier_invoice_number": number,
      "arrival_number": 12345,
      "invoice_date": "2026-10-01",
      "total": total,
      "currency": currency,
      "ore_rounding": rounding,
      "status": "registered",
      "voucher": voucher,
      "payment": payment,
    }
    out.append([locale, {"invoice": invoice, "count": 1, "twin": None, "needs_acknowledgement": True}])
    newest = {**invoice, "id": "si-2", "supplier_invoice_number": "NEWEST", "invoice_date": "202403-02-05"}
    out.append([locale, {"invoice": newest, "count": 3, "twin": invoice, "needs_acknowledgement": True}])
    out.append([locale, {"invoice": newest, "count": 1, "twin": None, "needs_acknowledgement": True}])
  return out


_ROW_AMOUNTS = [0, 0.02, 1, 3.33, 99.99, 100.03, 1234.57, 3995, 14055, 87654.31, 1.005, 4000.004, -1000, -0.5]
_RATES = [0.25, 0.12, 0.06, 0, 0.0833]
_SHARES = [None, 0, 0.0001, 0.125, 0.3333333333333333, 0.5, 0.8, 0.9999, 1, 1.5, -0.1]
_VAT_OFF_BY = [-0.01, 0, 0.01]


def _with_share(row: dict[str, Any], share: float | None) -> dict[str, Any]:
  return row if share is None else {**row, "vat_deduction_share": share}


def book_cases() -> list[list[Any]]:
  out: list[list[Any]] = []
  for amount, rate, share in itertools.product(_ROW_AMOUNTS, _RATES, _SHARES):
    row = {"amount": amount, "vat_rate": rate, "account_number": "5615"}
    stated = {**row, "invoiced_vat": round(amount * rate + 0.01, 2)}
    out.append([[_with_share(row, share), _with_share(stated, share), row], True])
  out.append([[{"amount": 4000, "vat_rate": 0.25, "vat_deduction_share": 0.5}], False])
  out.append([[{"amount": 4000, "vat_rate": 0.25, "vat_amount": 1000, "vat_deduction_share": 0}], True])
  out.append([[], True])
  return out


def staged_cases() -> list[list[Any]]:
  out: list[list[Any]] = []
  for amount, rate, off, share in itertools.product(_ROW_AMOUNTS, _RATES, _VAT_OFF_BY, _SHARES[1:]):
    lines = [
      {"line_number": 1, "line_total": amount, "vat_rate": rate, "vat_amount": round(amount * rate + off, 2), "account_number": "5615"},
      {"line_number": 2, "line_total": 495, "vat_rate": 0.25, "vat_amount": 123.75, "account_number": "5690"},
      {"line_number": 3, "line_total": 800, "vat_rate": 0, "vat_amount": 0, "account_number": "5612"},
    ]
    out.append([lines, {"$map": [[1, share]]}])
    out.append([lines, {"$map": [[4, share], [2, share], [3, share]]}])
  return out


def _record(module: str, export: str, all_cases: list[list[Any]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in all_cases]}, f)
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  _record("parity:purchasing_api09_oracle.ts", "referenceText", cases(), "reused_reference_text")
  _record("src/lib/supplier-invoices/limited-deduction.ts", "bookLimitedDeduction", book_cases(), "book_limited_deduction")
  _record("src/lib/supplier-invoices/limited-deduction.ts", "deductStagedLines", staged_cases(), "deduct_staged_lines")


if __name__ == "__main__":
  main()
