"""Re-record the purchasing.api.06 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api06.py         # writes the *.expected.json.gz files

- lib/supplier-invoices/rounding-item.ts: supplierInvoiceRoundingItem over seeded gaps (around zero, the half krona and
  its neighbours, double drift such as 444192 - 444191.91) in SEK and other currencies, and isSupplierInvoiceRoundingItem
  over seeded items (3740 and neighbours, zero and non-zero rates, null) and amounts.
- lib/supplier-invoices/payment-details-backfill.ts: isValidIban, isValidBic, cleanSupplierPaymentDetails and
  planSupplierPaymentBackfill over seeded details (real and misread IBANs with JS and non-JS whitespace, lower case,
  8/11/other-length BICs, valid and invalid bankgiro and plusgiro numbers, nulls) and existing supplier columns.
- lib/supplier-invoices/display-figures.ts: supplierInvoiceDisplayFigures over seeded totals (whole kronor, the half
  krona, negative credit totals) for every flag and currency.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
SEED = 20261124
ROUNDING = "src/lib/supplier-invoices/rounding-item.ts"
BACKFILL = "src/lib/supplier-invoices/payment-details-backfill.ts"

_CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "USD", "sek", ""]
_GAPS: list[float] = [0, 0.004, 0.005, -0.005, 0.01, 0.09, 0.25, -0.25, 0.49, 0.5, -0.5, 0.501, 0.51, -0.51, 1, -1, 444192 - 444191.91, 0.1 + 0.2, 0.3 - 0.1]


def gap_cases(rng: random.Random) -> list[dict[str, object]]:
  cases: list[dict[str, object]] = [{"args": [g, c]} for g in _GAPS for c in ["SEK", "EUR"]]
  for _ in range(1200):
    gap = rng.choice([round(rng.uniform(-1, 1), 3), round(rng.uniform(-0.6, 0.6), 2), rng.uniform(-0.6, 0.6)])
    cases.append({"args": [gap, rng.choice(_CURRENCIES)]})
  return cases


def predicate_cases(rng: random.Random) -> list[dict[str, object]]:
  cases = []
  for _ in range(1500):
    item = {"account_number": rng.choice(["3740", "3740", "3741", "6110", "2440"]), "vat_rate": rng.choice([0, 0, 0.25, 0.12, 0.06, None])}
    amount = rng.choice([0, 0.5, -0.5, 0.51, -0.51, 0.25, -0.25, 100, round(rng.uniform(-1, 1), 2), None])
    cases.append({"args": [item, amount, rng.choice(_CURRENCIES)]})
  return cases


_IBANS = [
  "SE45 5000 0000 0583 9825 7466",
  "SE4550000000058398257466",
  "se4550000000058398257466",
  "SE4550000000058398257467",
  "DE89370400440532013000",
  "DE89 3704 0044 0532 0130 00",
  "GB82WEST12345698765432",
  "GB82 WEST 1234 5698 7654 32",
  "NO9386011117947",
  "SE45 5000 0000　0583 9825 7466",
  "SE45\u00855000 0000 0583 9825 7466",
  "991-2346",
  "",
  None,
  "SE00",
  "XX0000000000000000",
]
_BICS = ["ESSESESS", "essesess", "DEUTDEFF500", "DEUT DEFF 500", "ESSE", "ESSESESSX", "HANDSESS", "12345678", "", None, "ESSESES S"]
_BANKGIROS = ["5050-1055", "50501055", "991-2346", "9912346", "12", "5050-1056", "  5050-1055  ", "", None, " 5050-1055"]
_PLUSGIROS = ["123-4", "1234", "12345-6", "28 65 43-4", "123-5", "", None]


def _details(rng: random.Random) -> dict[str, object] | None:
  if rng.random() < 0.05:
    return None
  out: dict[str, object] = {}
  for key, pool in (("bankgiro", _BANKGIROS), ("plusgiro", _PLUSGIROS), ("iban", _IBANS), ("bic", _BICS)):
    if rng.random() < 0.7:
      out[key] = rng.choice(pool)
  return out


def _existing(rng: random.Random) -> dict[str, object]:
  return {
    "bankgiro": rng.choice([None, "", "  ", "991-2346"]),
    "plusgiro": rng.choice([None, "", "123-4"]),
    "iban": rng.choice([None, "", "DE89370400440532013000"]),
    "bic": rng.choice([None, "", "ESSESESS"]),
  }


def iban_cases(rng: random.Random) -> list[dict[str, object]]:
  cases: list[dict[str, object]] = [{"args": [i]} for i in _IBANS]
  digits = "0123456789"
  for _ in range(600):
    body = "".join(rng.choice(digits) for _ in range(rng.randint(10, 32)))
    cases.append({"args": [rng.choice(["SE", "DE", "GB", "se", "S1"]) + body]})
  return cases


def bic_cases() -> list[dict[str, object]]:
  return [{"args": [b]} for b in _BICS]


def clean_cases(rng: random.Random) -> list[dict[str, object]]:
  return [{"args": [_details(rng)]} for _ in range(1500)]


def plan_cases(rng: random.Random) -> list[dict[str, object]]:
  return [{"args": [_existing(rng), _details(rng)]} for _ in range(1500)]


def figures_cases(rng: random.Random) -> list[dict[str, object]]:
  totals: list[float] = [0, 500, 1234.37, 99.5, -99.5, 100.49, 100.5, -18562.5, 18562.5, 0.01, -0.01, 20056.25]
  cases = []
  for _ in range(1500):
    invoice: dict[str, object] = {"total": rng.choice([*totals, round(rng.uniform(-20000, 20000), 2)]), "currency": rng.choice(_CURRENCIES)}
    flag = rng.choice(["absent", None, True, False])
    if flag != "absent":
      invoice["ore_rounding"] = flag
    cases.append({"args": [invoice]})
  return cases


def record(module: str, export: str, cases: list[dict[str, object]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(SEED)
  record(ROUNDING, "supplierInvoiceRoundingItem", gap_cases(rng), "supplier_invoice_rounding_item")
  record(ROUNDING, "isSupplierInvoiceRoundingItem", predicate_cases(rng), "is_supplier_invoice_rounding_item")
  record(BACKFILL, "isValidIban", iban_cases(rng), "is_valid_iban")
  record(BACKFILL, "isValidBic", bic_cases(), "is_valid_bic")
  record(BACKFILL, "cleanSupplierPaymentDetails", clean_cases(rng), "clean_supplier_payment_details")
  record(BACKFILL, "planSupplierPaymentBackfill", plan_cases(rng), "plan_supplier_payment_backfill")
  record("src/lib/supplier-invoices/display-figures.ts", "supplierInvoiceDisplayFigures", figures_cases(rng), "supplier_invoice_display_figures")


if __name__ == "__main__":
  sys.exit(main())
