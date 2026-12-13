"""Generate the BAS 2026 data modules and re-record the ledger parity fixtures from Accounted (PLAN §5 ledger, §6.2).

  docs/port/tools/parity/setup.sh                    # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_ledger.py # writes api/accounts/bas_data/*.py and the *.expected.json.gz

The BAS catalogue (src/lib/bookkeeping/bas-data/class-*.ts, ~1,286 accounts) is data, so it is generated, never
hand-ported: ledger_oracle.ts#basClasses reads each class file as Accounted exports it and this script writes one
Python module per TS file (same names, snake_case), in the TS order.

| Fixture (under ledger/)                         | TS                                                       | Python                                            |
| ----------------------------------------------- | -------------------------------------------------------- | ------------------------------------------------- |
| bas_reference.expected.json.gz                  | src/lib/bookkeeping/bas-reference.ts#getBASReference     | api.accounts.bas_reference.get_bas_reference      |
| is_standard_bas_account.expected.json.gz        | src/lib/bookkeeping/bas-reference.ts#isStandardBASAccount | api.accounts.bas_reference.is_standard_bas_account |
| bas_account_numbers.expected.json.gz            | src/lib/bookkeeping/bas-account-numbers.ts#BAS_ACCOUNT_NUMBERS | api.accounts.bas_reference.BAS_ACCOUNT_NUMBERS |
| classify_account.expected.json.gz               | src/lib/bookkeeping/account-classifier.ts#classifyAccount | api.accounts.account_classifier.classify_account  |
| classify_account_heuristic.expected.json.gz     | src/lib/bookkeeping/account-classifier-heuristic.ts#classifyAccountHeuristic | api.accounts.account_classifier.classify_account_heuristic |
| account_class_type_conflict.expected.json.gz    | src/lib/bookkeeping/chart-of-accounts-service.ts#accountClassTypeConflict | api.accounts.chart_of_accounts_service.account_class_type_conflict |
| format_currency_amount.expected.json.gz         | src/lib/currency/riksbanken.ts#formatCurrencyAmount       | api.currency.riksbanken.format_currency_amount    |
| convert_to_sek.expected.json.gz                 | src/lib/currency/riksbanken.ts#convertToSEK              | api.currency.riksbanken.convert_to_sek            |
| get_account_name.expected.json.gz               | src/lib/bookkeeping/client-account-names.ts#getAccountName | api.accounts.client_account_names.get_account_name |
| format_account_with_name.expected.json.gz       | src/lib/bookkeeping/client-account-names.ts#formatAccountWithName | api.accounts.client_account_names.format_account_with_name |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import gzip
import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
LEDGER = ROOT / "services/api/src/api/tests/parity/ledger"
BAS_DATA = ROOT / "services/api/src/api/accounts/bas_data"

CLASS_FILES = {
  "class_1_assets": ("class-1-assets.ts", "CLASS_1_ACCOUNTS"),
  "class_2_equity_liabilities": ("class-2-equity-liabilities.ts", "CLASS_2_ACCOUNTS"),
  "class_3_revenue": ("class-3-revenue.ts", "CLASS_3_ACCOUNTS"),
  "class_4_purchases": ("class-4-purchases.ts", "CLASS_4_ACCOUNTS"),
  "class_5_external_expenses": ("class-5-external-expenses.ts", "CLASS_5_ACCOUNTS"),
  "class_6_other_external": ("class-6-other-external.ts", "CLASS_6_ACCOUNTS"),
  "class_7_personnel": ("class-7-personnel.ts", "CLASS_7_ACCOUNTS"),
  "class_8_financial": ("class-8-financial.ts", "CLASS_8_ACCOUNTS"),
}
# Functions a class file exports beside its data, hand-ported and appended to the generated module.
CLASS_FILE_FUNCTIONS = {
  "class_2_equity_liabilities": '''

def is_bas_equity_group_account(account_number: str) -> bool:
  """Whether an account lies in BAS kontogrupp 20, Eget kapital. A chart built on BAS keeps all equity there,
  sub-accounts this reference does not list included, so the group decides where get_bas_reference has no row."""
  return account_number.startswith("20")''',
}
FIELDS = ("account_number", "account_name", "account_class", "account_group", "account_type", "normal_balance", "description", "sru_code", "k2_excluded")


def run(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=dict(os.environ))


def py_literal(value: object) -> str:
  if value is None:
    return "None"
  if isinstance(value, bool):
    return "True" if value else "False"
  if isinstance(value, int):
    return str(value)
  # json.dumps escapes as a Python str literal would read it back (ensure_ascii=False keeps å/ä/ö readable).
  return json.dumps(value, ensure_ascii=False)


def write_data_modules(classes: dict[str, list[dict[str, object]]]) -> None:
  BAS_DATA.mkdir(exist_ok=True)
  for module, (ts_file, const) in CLASS_FILES.items():
    body: list[str] = []
    for account in classes[module]:
      assert set(account) == set(FIELDS), account
      body.append("  {")
      body.extend(f"    {json.dumps(field)}: {py_literal(account[field])}," for field in FIELDS)
      body.append("  },")
    # ruff format keeps these lines as written (one key per line), so the noqa goes only where one is too long.
    too_long = any(len(line) > 160 for line in body)
    lines = [
      f"# GENERATED by docs/port/tools/parity/record_ledger.py from src/lib/bookkeeping/bas-data/{ts_file}.",
      "# Do not edit by hand: re-run the recorder against Accounted.",
      *(["# ruff: noqa: E501 (the catalogue's descriptions are kept whole, as in the TS)"] if too_long else []),
      "",
      "from api.accounts.bas_types import BASReferenceAccount",
      "",
      f"{const}: list[BASReferenceAccount] = [",
    ]
    lines.extend(body)
    lines.append("]")
    if module in CLASS_FILE_FUNCTIONS:
      lines.append(CLASS_FILE_FUNCTIONS[module])
    (BAS_DATA / f"{module}.py").write_text("\n".join(lines) + "\n")
  imports = [f"from api.accounts.bas_data.{module} import {const}" for module, (_, const) in CLASS_FILES.items()]
  index = [
    '"""The BAS 2026 catalogue (src/lib/bookkeeping/bas-data/index.ts): every class file, in class order."""',
    "",
    "# GENERATED by docs/port/tools/parity/record_ledger.py. Do not edit by hand.",
    "",
    *imports,
    "from api.accounts.bas_types import BASReferenceAccount",
    "",
    "BAS_REFERENCE: list[BASReferenceAccount] = [",
    *(f"  *{const}," for _, const in CLASS_FILES.values()),
    "]",
  ]
  (BAS_DATA / "__init__.py").write_text("\n".join(index) + "\n")


def account_numbers(known: list[str]) -> list[str]:
  out = list(known)
  # Every 4-digit number (the classifier's whole domain), then the shapes callers can hand it.
  out += [f"{n:04d}" for n in range(10_000)]
  out += ["", "1", "19", "193", "19301", "0000", "9999", "abcd", "x930", " 1930", "1930 ", "1580", "8999", "89", "8", "21", "2"]
  seen: set[str] = set()
  return [n for n in out if not (n in seen or seen.add(n))]


CURRENCIES = ["SEK", "EUR", "USD", "GBP", "NOK", "DKK", "CHF"]
NEG_ZERO = {"$num": "-0"}


def amounts() -> list[object]:
  """Money-shaped doubles: zero (both signs), fractions and half-öre ties, negatives, thousands groups, large values."""
  base: list[object] = [0, NEG_ZERO, 0.004, 0.005, 0.01, 0.1, 0.125, 0.135, 0.5, 0.995, 1, 1.005, 1.015, 2.675, 9.995]
  base += [12.3, 99.99, 100, 999.995, 1000, 1234.5, 1234.56, 12345.678, 99999.995, 100000, 1234567.891, 12345678.9]
  base += [987654321.12, 1e12, 1e15 + 0.3, 2**53, 1e21, 1.5e-7]
  return base + [-a for a in base if isinstance(a, int | float) and a != 0]


def record_riksbanken(t: Path) -> None:
  riks = "src/lib/currency/riksbanken.ts"
  values = amounts()
  run(riks, "formatCurrencyAmount", [[a, c] for a in values for c in CURRENCIES], LEDGER / "format_currency_amount.expected.json.gz", t)
  rates = [1, 11.42, 10.4567, 0.9876, 13.5, 1.55, 0.1, 0]
  run(riks, "convertToSEK", [[a, r] for a in values for r in rates], LEDGER / "convert_to_sek.expected.json.gz", t)


CLIENT_ACCOUNT_NAMES_MAPPED = 72


def record_client_account_names(t: Path) -> None:
  """The UI name map (ACCOUNT_NAMES is not exported, so its keys are found by probing): every 4-digit number covers
  all mapped keys, plus unmapped shapes. The recorder checks that exactly the 72 mapped numbers came back named."""
  names = "src/lib/bookkeeping/client-account-names.ts"
  numbers = [f"{n:04d}" for n in range(10_000)] + ["", "15100", "193", " 1930", "1930 ", "abcd"]
  out = LEDGER / "get_account_name.expected.json.gz"
  run(names, "getAccountName", [[n] for n in numbers], out, t)
  with gzip.open(out, "rt") as f:
    named = [c for c in json.load(f)["cases"] if c["result"] != c["args"][0]]
  assert len(named) == CLIENT_ACCOUNT_NAMES_MAPPED, len(named)
  run(names, "formatAccountWithName", [[n] for n in numbers], LEDGER / "format_account_with_name.expected.json.gz", t)


def main() -> None:
  LEDGER.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    dump = t / "bas.json"
    run("parity:ledger_oracle.ts", "basClasses", [[]], dump, t)
    classes = json.loads(dump.read_text())["cases"][0]["result"]
    write_data_modules(classes)

    known = [a["account_number"] for accounts in classes.values() for a in accounts]
    numbers = account_numbers(known)
    bas = "src/lib/bookkeeping/bas-reference.ts"
    run(bas, "getBASReference", [[n] for n in numbers], LEDGER / "bas_reference.expected.json.gz", t)
    run(bas, "isStandardBASAccount", [[n] for n in numbers], LEDGER / "is_standard_bas_account.expected.json.gz", t)
    run("parity:ledger_oracle.ts", "basAccountNumbers", [[]], LEDGER / "bas_account_numbers.expected.json.gz", t)
    run("src/lib/bookkeeping/account-classifier.ts", "classifyAccount", [[n] for n in numbers], LEDGER / "classify_account.expected.json.gz", t)
    run(
      "src/lib/bookkeeping/account-classifier-heuristic.ts",
      "classifyAccountHeuristic",
      [[n] for n in numbers],
      LEDGER / "classify_account_heuristic.expected.json.gz",
      t,
    )
    types = ["asset", "equity", "liability", "revenue", "expense", "untaxed_reserves", "bogus", ""]
    probes = ["1930", "2010", "2110", "2150", "2440", "3001", "4010", "5010", "6110", "7010", "8010", "8410", "8999", "0100", "9100", "21", "", "x"]
    run(
      "src/lib/bookkeeping/chart-of-accounts-service.ts",
      "accountClassTypeConflict",
      [[n, ty] for n in probes for ty in types],
      LEDGER / "account_class_type_conflict.expected.json.gz",
      t,
    )
    record_riksbanken(t)
    record_client_account_names(t)


if __name__ == "__main__":
  main()
