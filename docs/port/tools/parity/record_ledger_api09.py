"""Record ledger.api.09's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_ledger_api09.py # writes ledger/api09_*.expected.json.gz

| Fixture (under ledger/)                        | TS                                                                  | Python                                                       |
| ---------------------------------------------- | ------------------------------------------------------------------- | ------------------------------------------------------------ |
| api09_owner_values                             | ledger_api09_oracle.ts#ownerValues (roles, packs, bas-data maps, RESULTATKONTO_FIRST/LAST) | api.accounts.account_roles, api.accounts.bas_data.*, api.bookkeeping.result_account_ranges |
| api09_resolve_account_role                     | account-roles/index.ts#resolveAccountRole (the error's fields)      | api.accounts.account_roles.resolve_account_role              |
| api09_is_accumulated_contra_account            | bas-data/accumulated-contra-accounts.ts                             | api.accounts.bas_data.accumulated_contra_accounts            |
| api09_is_arets_resultat_account, _is_resultatkonto, _is_revenue_account, _is_year_end_account | bas-data/result-accounts.ts | api.accounts.bas_data.result_accounts            |
| api09_se_purchase_categories_for_account, _pack_accounts_for | bas-data/purchase-category-accounts.ts                | api.accounts.bas_data.purchase_category_accounts             |
| api09_is_month_end                             | currency-revaluation-monthly.ts#isMonthEnd                          | api.currency.revaluation_monthly.is_month_end                |
| api09_parse_ecb_csv                            | currency/ecb.ts#parseEcbCsv                                         | api.currency.ecb.parse_ecb_csv                               |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
LEDGER = ROOT / "services/api/src/api/tests/parity/ledger"
ORACLE = "parity:ledger_api09_oracle.ts"


def run(module: str, export: str, cases: list[list[object]], name: str, tmp: Path, *, server: bool = False) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = LEDGER / f"{name}.expected.json.gz"
  # A module behind `server-only` loads with the react-server condition, as Next.js resolves it.
  conditions = ["--conditions", "react-server"] if server else []
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), *conditions], check=True, env=dict(os.environ))


def accounts() -> list[str]:
  """Every 4-digit number, the sub-account and junk shapes callers hand the predicates."""
  out = [f"{n:04d}" for n in range(10_000)]
  out += ["", "1", "19", "193", "19301", "10190", "54210", "89901", "30001", "9", "89", "88", "abcd", "x930", " 1930", "1930 "]
  out += ["1930\n", "٣٠١٠", "３０１０", "3010a", "-301", "8990.5", "0000", "2099", "2010"]
  return out


def dates() -> list[str]:
  out: list[str] = []
  for year in (2023, 2024, 2025, 2026, 2028, 2100, 2000):
    for month in range(1, 13):
      for day in (1, 15, 27, 28, 29, 30, 31):
        out.append(f"{year:04d}-{month:02d}-{day:02d}")
  # Invalid shapes are left out: both sides throw on them (new Date().toISOString(), date.fromisoformat).
  return [d for d in out if _valid(d)]


def _valid(day: str) -> bool:
  import datetime

  try:
    datetime.date.fromisoformat(day)
  except ValueError:
    return False
  return True


HEADER = "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE"


def csv_cases() -> list[list[object]]:
  rng = random.Random(9)
  bodies: list[str] = [
    "",
    HEADER,
    "KEY,TIME_PERIOD\nX,2026-09-30",
    "TIME_PERIOD,OBS_VALUE\n2026-09-30,11.331",
    "OBS_VALUE,TIME_PERIOD\n11.5,2026-09-30\n11.4,2026-10-01",
    f"{HEADER}\r\nEXR.D.SEK.EUR.SP00.A,D,SEK,EUR,SP00,A,2026-09-30,11.331\r\n",
    f"{HEADER}\n\n   \nEXR.D.SEK.EUR.SP00.A,D,SEK,EUR,SP00,A,2026-10-01,11.29\n",
    f"{HEADER}\nEXR.D.SEK.EUR.SP00.A,D,SEK,EUR,SP00,A,2026-09-30",
    f"{HEADER}\nshort,row",
    "TIME_PERIOD,OBS_VALUE,TIME_PERIOD\n2026-09-30,1.5,2026-10-02",
  ]
  values = ["11.331", "NaN", "0", "-1", " 11.4", "11.4x", "1e2", "Infinity", "", ".5", "1.", "11,4", "0x10", "+3.2", "1e400", "5e-324"]
  days = ["2026-09-29", "2026-09-30", "2026-10-01", "2026-10-05", "2024-06-30", "2024-07-01", "2024-07-02", "30/09/2026", "2026-9-30", ""]
  for _ in range(400):
    rows = [f"EXR.D.SEK.EUR.SP00.A,D,SEK,EUR,SP00,A,{rng.choice(days)},{rng.choice(values)}" for _ in range(rng.randint(1, 6))]
    bodies.append("\n".join([HEADER, *rows]))
  cases: list[list[object]] = []
  for body in bodies:
    for on_or_after in ("2026-09-30", "2024-06-30", "2026-10-02"):
      cases.append([body, "SEK", on_or_after])
  return cases


def main() -> None:
  LEDGER.mkdir(parents=True, exist_ok=True)
  numbers = [[n] for n in accounts()]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    run(ORACLE, "ownerValues", [[]], "api09_owner_values", t)
    role_probe = [
      "bank",
      "accounts_receivable",
      "rounding",
      "late_payment_interest_income",
      "rot_rut_receivable",
      "cash",
      "",
      "Bank",
      "toString",
      "__proto__",
      "hasOwnProperty",
    ]
    jurisdictions = ["SE", "NO", "", "se", "toString", "__proto__", "constructor"]
    run(ORACLE, "resolveRole", [[j, r] for j in jurisdictions for r in role_probe], "api09_resolve_account_role", t)

    contra = "src/lib/bookkeeping/bas-data/accumulated-contra-accounts.ts"
    run(contra, "isAccumulatedContraAccount", numbers, "api09_is_accumulated_contra_account", t)
    result = "src/lib/bookkeeping/bas-data/result-accounts.ts"
    run(result, "isAretsResultatAccount", numbers, "api09_is_arets_resultat_account", t)
    run(result, "isResultatkonto", numbers, "api09_is_resultatkonto", t)
    run(result, "isRevenueAccount", numbers, "api09_is_revenue_account", t)
    year_end = [[n, r] for n in accounts()[::7] + ["2099", "2010", "8810", "8999"] for r in ("2099", "2010")]
    run(result, "isYearEndAccount", year_end, "api09_is_year_end_account", t)
    purchase = "src/lib/bookkeeping/bas-data/purchase-category-accounts.ts"
    run(purchase, "sePurchaseCategoriesForAccount", numbers, "api09_se_purchase_categories_for_account", t)
    run(ORACLE, "packAccountsFor", [["expense.software.saas"], ["expense.fees.royalties"], ["expense.unknown"], [""]], "api09_pack_accounts_for", t)

    run("src/lib/bookkeeping/currency-revaluation-monthly.ts", "isMonthEnd", [[d] for d in dates()], "api09_is_month_end", t, server=True)
    run("src/lib/currency/ecb.ts", "parseEcbCsv", csv_cases(), "api09_parse_ecb_csv", t)


if __name__ == "__main__":
  main()
