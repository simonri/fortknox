"""Re-record banking.api.04's parity fixtures from Accounted (PLAN §6.2: the bank-transaction conversion feeds the
ledger's amount, date, description and dedup id).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_api04.py

Covers src/extensions/general/enable-banking/lib/history-window.ts (historyWindowDays, dateFromDaysBefore over a date
corpus where V8's `new Date('YYYY-MM-DDT00:00:00Z')` rolls a day past the month's end and refuses month 13, day 00
and day 32, plus seeded pairs), api-client.ts' convertTransaction over seeded transactions (amount strings parseFloat
reads differently from Decimal: '250.00', '1e3', ' 12.5abc', '-0', '.5'; the id fallback `${booking_date}_${amount}`;
remittance lines that are blank to String.prototype.trim; creditor/debtor names and accounts in every scheme; both code
shapes) and pickAccountIdentifier, and transaction-label.ts' deriveTransactionLabel over a code corpus. Every
transaction carries a booking or value date, so no result depends on today. Seeded: a re-record against the same
Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
HISTORY = "src/extensions/general/enable-banking/lib/history-window.ts"
API_CLIENT = "src/extensions/general/enable-banking/lib/api-client.ts"
LABEL = "src/extensions/general/enable-banking/lib/transaction-label.ts"
SEED = 20261118

DAYS = [
  "2026-02-07",
  "2026-06-07",
  "2026-02-28",
  "2026-02-29",
  "2026-02-30",
  "2026-02-31",
  "2026-04-31",
  "2024-02-29",
  "2026-02-00",
  "2026-02-32",
  "2026-13-01",
  "2026-00-10",
  "2026-1-5",
  "20260101",
  "2026-02",
  "2026",
  "+002026-01-01",
  "-000001-01-01",
  "0000-01-01",
  "1970-01-01",
  "1969-12-31",
  "2026-02-07 ",
  " 2026-02-07",
  "2026-02-07T",
  "",
  "not-a-date",
  "9999-12-31",
  "2100-03-01",
]


def _history_cases(rng: random.Random) -> tuple[list[list[object]], list[list[object]]]:
  windows: list[list[object]] = [[a, b] for a in DAYS for b in DAYS[:8]]
  windows += [[None, "2026-06-07"], ["2026-02-07", None], [None, None]]
  befores: list[list[object]] = [[d, n] for d in DAYS for n in (0, 1, 30, 54, 60, 90, 120, 365, -3)]
  befores.append([None, 30])
  for _ in range(400):
    y, m, d = rng.randrange(1990, 2040), rng.randrange(1, 13), rng.randrange(1, 32)
    y2, m2, d2 = rng.randrange(1990, 2040), rng.randrange(1, 13), rng.randrange(1, 32)
    windows.append([f"{y:04d}-{m:02d}-{d:02d}", f"{y2:04d}-{m2:02d}-{d2:02d}"])
    befores.append([f"{y:04d}-{m:02d}-{d:02d}", rng.randrange(0, 800)])
  return windows, befores


AMOUNTS = ["250.00", "100", "0.1", "1e3", " 12.5abc", "-0", "-42.10", ".5", "1234567.891", "0.30000000000000004", "abc", "", "999999999999.99"]
NAMES = [None, "", "Telia AB", "  ", "Åhléns"]
IDS = [
  None,
  {"iban": "SE4550000000058398257466"},
  {"other": {"identification": "50001234567", "scheme_name": "BBAN"}},
  {"other": {"identification": "5050-1234", "scheme_name": "bgnr"}},
  {"other": {"identification": "4571********1234", "scheme_name": "CPAN"}},
  {"iban": "", "other": {"identification": "", "scheme_name": "BBAN"}},
  {},
]
ADDITIONAL = [
  None,
  [],
  [{"identification": "SE4550000000058398257466", "scheme_name": "IBAN"}],
  [{"identification": "12345", "scheme_name": "CUST"}, {"identification": "900-1234", "scheme_name": "PGNR"}],
  [{"identification": "", "scheme_name": "IBAN"}],
]
CODES = [
  None,
  "",
  "   ",
  "PMNT/CCRD",
  "PMNT-CCRD-POSD",
  "pmnt.rcdt.esct",
  "PMNT",
  "PMNT/XXXX",
  "INTEREST PAYMENT",
  "Ränta",
  "ränta",
  "ACCOUNT FEE",
  "FEES",
  "Kortköp/uttag",
  "ATM WITHDRAWAL",
  "CASH-WDL",
  "SALARY",
  "LÖN",
  "ÅLÖN",
  "_PMNT_RDDT",
  {"description": "Card purchase", "code": "PMNT", "sub_code": "CCRD"},
  {"description": "Card purchase", "code": None, "sub_code": None},
  {"description": "", "code": None, "sub_code": None},
  {"code": "PMNT", "sub_code": "  "},
]
MCCS = [None, "5411", "6011", 5411, " 6011 ", "1234", ""]
REMITTANCE = [None, [], ["Faktura 123", " "], ["   "], ["﻿"], [" "], ["a", "b"], [" "]]


def _transaction(rng: random.Random) -> dict[str, object]:
  tx: dict[str, object] = {"transaction_amount": {"amount": rng.choice(AMOUNTS), "currency": rng.choice(["SEK", "EUR", ""])}}
  dates = rng.choice([("2024-06-15", None), (None, "2024-06-16"), ("2024-06-15", "2024-06-14"), ("", "2024-06-14")])
  if dates[0] is not None:
    tx["booking_date"] = dates[0]
  if dates[1] is not None:
    tx["value_date"] = dates[1]
  indicator = rng.choice(["CRDT", "DBIT", None])
  if indicator:
    tx["credit_debit_indicator"] = indicator
  for key, choices in (("entry_reference", [None, "", "ref-1"]), ("transaction_id", [None, "tx-1"])):
    value = rng.choice(choices)
    if value is not None:
      tx[key] = value
  for side in ("creditor", "debtor"):
    name = rng.choice(NAMES)
    if name is not None:
      tx[f"{side}_name"] = name
    nested = rng.choice(NAMES)
    if nested is not None:
      tx[side] = {"name": nested}
    account = rng.choice(IDS)
    if account is not None:
      tx[f"{side}_account"] = account
    extra = rng.choice(ADDITIONAL)
    if extra is not None:
      tx[f"{side}_account_additional_identification"] = extra
  remittance = rng.choice(REMITTANCE)
  if remittance is not None:
    tx["remittance_information"] = remittance
  for key in ("bank_transaction_code", "proprietary_bank_transaction_code"):
    code = rng.choice(CODES)
    if code is not None:
      tx[key] = code
  mcc = rng.choice(MCCS)
  if mcc is not None:
    tx["merchant_category_code"] = mcc
  return tx


def _label_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  strings = [c for c in CODES if not isinstance(c, dict)]
  for bank in strings:
    for proprietary in (None, "INTEREST", "PMNT"):
      for credit in (None, True, False):
        cases.append([{"bankTransactionCode": bank, "proprietaryBankTransactionCode": proprietary, "isCredit": credit}])
  for mcc in MCCS:
    cases.append([{"mcc": mcc, "bankTransactionCode": "PMNT/CCRD"}])
  return cases


def _record(module: str, export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  windows, befores = _history_cases(rng)
  _record(HISTORY, "historyWindowDays", windows, "history_window_days.expected.json.gz")
  _record(HISTORY, "dateFromDaysBefore", befores, "date_from_days_before.expected.json.gz")
  transactions = [[_transaction(rng), rng.choice(["SEK", "EUR"])] for _ in range(1500)]
  _record(API_CLIENT, "convertTransaction", transactions, "convert_transaction.expected.json.gz")
  identifiers = [[account, extra] for account in IDS for extra in ADDITIONAL]
  _record(API_CLIENT, "pickAccountIdentifier", identifiers, "pick_account_identifier.expected.json.gz")
  _record(LABEL, "deriveTransactionLabel", _label_cases(), "derive_transaction_label.expected.json.gz")


if __name__ == "__main__":
  main()
