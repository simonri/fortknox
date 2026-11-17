"""Re-record the periodisering interim-account parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_bookkeeping_accruals_accounts.py  # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/accruals/account-suggestions.ts (suggestBalanceAccount, isValidBalanceAccount,
resolveBookingAccount): the BAS 17xx/29xx interim account a deferred line is booked to. Every 4-digit account runs in
both directions, plus the strings where JS /^17\\d{2}$/ and a Python regex could differ (trailing newline, non-ASCII
digits, short and long numbers). The inputs are fixed, so a re-record reproduces the files byte for byte.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
MODULE = "src/lib/bookkeeping/accruals/account-suggestions.ts"
DIRECTIONS = ("expense", "revenue")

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


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), MODULE, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  pairs: list[list[object]] = [[d, a] for d in DIRECTIONS for a in accounts()]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("suggestBalanceAccount", pairs, BOOKKEEPING / "accruals_suggest_balance_account.expected.json.gz", t)
    record("isValidBalanceAccount", pairs, BOOKKEEPING / "accruals_is_valid_balance_account.expected.json.gz", t)
    record("resolveBookingAccount", booking_cases(), BOOKKEEPING / "accruals_resolve_booking_account.expected.json.gz", t)


if __name__ == "__main__":
  sys.exit(main())
