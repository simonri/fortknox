"""Re-record the periodisering interim-account and invoice-line VAT treatment parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_bookkeeping_accruals_accounts.py  # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/accruals/account-suggestions.ts (suggestBalanceAccount, isValidBalanceAccount,
resolveBookingAccount, isAccruedBalanceAccount, suggestExpenseBalanceAccount, suggestRevenueBalanceAccount,
pastPeriodDeferralSuggestion): the BAS 17xx/29xx interim account a deferred or accrued line is booked to; and
src/lib/bookkeeping/invoice-line-vat-treatment.ts (getVatTreatmentForRate, resolveLineVatTreatment). Every 4-digit account runs in
both directions, plus the strings where JS /^17\\d{2}$/ and a Python regex could differ (trailing newline, non-ASCII
digits, short and long numbers). The inputs are fixed, so a re-record reproduces the files byte for byte.
"""

import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

from record_money import encode

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
MODULE = "src/lib/bookkeeping/accruals/account-suggestions.ts"
VAT_TREATMENT_MODULE = "src/lib/bookkeeping/invoice-line-vat-treatment.ts"
DIRECTIONS = ("expense", "revenue")

UNDEFINED = {"$undefined": True}

# [periodEnd, invoiceDate]: before, in and after the invoice month, and strings the YYYY-MM-DD shape check rejects or
# lets through (an impossible date passes it).
PERIOD_AND_INVOICE: list[list[object]] = [
  [end, invoice]
  for end in (
    "2026-02-28",
    "2026-02-31",
    "2026-03-01",
    "2026-03-31",
    "2026-04-30",
    "2025-12-31",
    "2026-00-00",
    "0000-01-01",
    "9999-12-31",
    "2026-2-28",
    "2026-02-28\n",
    " 2026-02-28",
    "2026-02-28T00:00:00Z",
    "2026-02-٢٨",
    "2026-02",
    "",
    None,
    UNDEFINED,
  )
  for invoice in ("2026-03-01", "2026-03-31", "2026-01-15", "2026-13-01", "2026-3-01", "2026-03-15\n", "2026-03", "", None, UNDEFINED)
]

EDGE_ACCOUNTS = [
  "",
  "1",
  "17",
  "171",
  "17000",
  "1710\n",
  "\n1710",
  " 1710",
  "1710 ",
  "17١٢",
  "17٠٠",
  "１７１０",
  "17ab",
  "17.0",
  "1e3",
  "29",
  "297",
  "29700",
  "2970\n",
  "29١٢",
  "50",
  "5",
  "52",
  "5615",
  "56150",
  "561",
  "63",
  "84",
  "8",
  "0050",
  "-5010",
  "5O10",
  "500",
  "50000",
  "520",
  "840",
  "630",
  "Hyra",
]


def accounts() -> list[str]:
  return [f"{n:04d}" for n in range(0, 10000)] + EDGE_ACCOUNTS


def booking_cases() -> list[list[object]]:
  period = {"accrual_period_start": "2026-01-01", "accrual_period_end": "2026-12-31"}
  items: list[dict[str, object]] = [
    {},
    {"accrual_period_start": "2026-01-01"},
    {"accrual_period_end": "2026-12-31"},
    {"accrual_period_start": "", "accrual_period_end": "2026-12-31"},
    {"accrual_period_start": None, "accrual_period_end": "2026-12-31"},
    period,
    {**period, "accrual_balance_account": None},
    {**period, "accrual_balance_account": ""},
    {**period, "accrual_balance_account": "1790"},
    {**period, "accrual_balance_account": "2990"},
    {"accrual_period_start": "", "accrual_period_end": "", "accrual_balance_account": "1710"},
  ]
  pl = ["5010", "5090", "5210", "5299", "5615", "5611", "6310", "6390", "8410", "8490", "4010", "6110", "3001", "3041", "1930", "", "50"]
  return [[d, item, account] for d in DIRECTIONS for item in items for account in pl]


def vat_rates() -> list[object]:
  """The rates in percent, the doubles beside them (rate / 100 may still round to 0.25), decimal rates and non-rates."""
  rates = [0.0, -0.0, math.nan, math.inf, -math.inf, 5e-324, 0.25, 0.12, 0.06, 1.0, 5.0, 7.0, 10.0, 20.0, 24.0, 26.0, 100.0]
  for rate in (25.0, 12.0, 6.0):
    rates += [rate, -rate, math.nextafter(rate, 0), math.nextafter(rate, 100), rate + 1e-9, rate + 0.01]
  return [encode(r) for r in rates]


def record(export: str, cases: list[list[object]], out: Path, tmp: Path, module: str = MODULE) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  pairs: list[list[object]] = [[d, a] for d in DIRECTIONS for a in accounts()]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("suggestBalanceAccount", pairs, BOOKKEEPING / "accruals_suggest_balance_account.expected.json.gz", t)
    record("isValidBalanceAccount", pairs, BOOKKEEPING / "accruals_is_valid_balance_account.expected.json.gz", t)
    record("resolveBookingAccount", booking_cases(), BOOKKEEPING / "accruals_resolve_booking_account.expected.json.gz", t)

    some_accounts = ["5010", "5615", "6310", "8410", "8490", "84", "4010", "3001", "1930", ""]
    balance_accounts = ["1710", "1790", "2960", "2970", "2990", "17", "2990\n", "1930", "", None, UNDEFINED]
    past, current = ["2026-02-28", "2026-03-15"], ["2026-03-31", "2026-03-15"]
    record(
      "isAccruedBalanceAccount",
      pairs + [[d, a] for d in DIRECTIONS for a in (None, UNDEFINED)],
      BOOKKEEPING / "accruals_is_accrued_balance_account.expected.json.gz",
      t,
    )
    record(
      "suggestExpenseBalanceAccount",
      [[a, *dates] for a in accounts() for dates in (past, current)] + [[a, *dates] for a in some_accounts for dates in PERIOD_AND_INVOICE],
      BOOKKEEPING / "accruals_suggest_expense_balance_account.expected.json.gz",
      t,
    )
    record("suggestRevenueBalanceAccount", PERIOD_AND_INVOICE, BOOKKEEPING / "accruals_suggest_revenue_balance_account.expected.json.gz", t)
    lines: list[dict[str, object]] = [{"direction": d, "targetAccount": a} for d in DIRECTIONS for a in (*some_accounts, None, UNDEFINED)]
    lines += [{"direction": d} for d in DIRECTIONS]
    record(
      "pastPeriodDeferralSuggestion",
      [[line, b, *dates] for line in lines for b in balance_accounts for dates in (past, current)]
      + [
        [line, b, *dates]
        for line in ({"direction": "expense", "targetAccount": "5010"}, {"direction": "revenue"})
        for b in balance_accounts
        for dates in PERIOD_AND_INVOICE
      ],
      BOOKKEEPING / "accruals_past_period_deferral_suggestion.expected.json.gz",
      t,
    )
    treatments = [
      "standard_25",
      "reduced_12",
      "reduced_6",
      "reverse_charge",
      "reverse_charge_domestic",
      "export",
      "exempt",
      "outside_scope",
      "",
      None,
      UNDEFINED,
    ]
    record("getVatTreatmentForRate", [[r] for r in vat_rates()], BOOKKEEPING / "vat_treatment_for_rate.expected.json.gz", t, VAT_TREATMENT_MODULE)
    record(
      "resolveLineVatTreatment",
      [[r, treatment] for r in vat_rates() for treatment in treatments],
      BOOKKEEPING / "resolve_line_vat_treatment.expected.json.gz",
      t,
      VAT_TREATMENT_MODULE,
    )


if __name__ == "__main__":
  sys.exit(main())
