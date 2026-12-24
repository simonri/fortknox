"""Re-record the purchasing.api.09 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api09.py         # writes the *.expected.json.gz files

lib/supplier-invoices/duplicate-sentences.ts (through purchasing_api09_oracle.ts): reusedReferenceText, and with it
paymentSentence, in both locales over every payment state, with and without a number, a verifikat and a twin, over
currencies, öresavrundning, and dates that are not dates.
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


def main() -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases()]}, f)
  out = OUT / "reused_reference_text.expected.json.gz"
  subprocess.run(["node", str(HERE / "run.mjs"), "parity:purchasing_api09_oracle.ts", "referenceText", f.name, "--out", str(out)], check=True)


if __name__ == "__main__":
  main()
