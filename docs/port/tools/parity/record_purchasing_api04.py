"""Re-record the purchasing.api.04 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api04.py         # writes the *.expected.json.gz files

- lib/expenses/expense-payout-candidates.ts: groupExpenseClaimsByPerson over seeded claim rows (employee and owner
  claimants with name variants differing in case and JS whitespace, every liability account, amounts as numbers,
  numeric strings, junk strings and null) and matchTransactionsToExpensePayouts over seeded outflows against the
  grouped people (shared totals, near misses, booked and is_business rows, currencies in either case).
- lib/receipt-hunt/agent-worklist.ts: nextStepKind over bank descriptors (portal vendors, Kivra chains, restaurants,
  counter purchases, tax and salary rows, invoice payments) with case and word-boundary variants.
- lib/receipt-hunt/document-claims.ts: sharedDocumentWarning over seeded claim lists and staged targets.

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
SEED = 20261123
CANDIDATES = "src/lib/expenses/expense-payout-candidates.ts"

_NAMES = ["Jakob", "jakob ", " JAKOB", "Jakob﻿", "Jakob\u0085", "Anna Berg", "Sara", "Ägare", "ägare ", ""]
_AMOUNTS: list[object] = [0.1, 0.2, 100, 1596, 798, 1240, 0.05, 99.995, -50, 0, "0.1", "1596.00", "", "abc", " 12.5 ", None, "1e2", "0x10"]
_DATES = ["2026-09-01", "2026-09-02", "2026-08-15", "2026-10-01", "2025-12-31", "2026-09-01T10:00:00Z"]


def _claims(rng: random.Random) -> list[dict[str, object]]:
  rows = []
  for i in range(rng.randint(0, 8)):
    employee = rng.choice([None, None, "emp-1", "emp-2"])
    rows.append(
      {
        "id": f"c{i}",
        "employee_id": employee,
        "claimant_name": rng.choice(_NAMES),
        "liability_account": rng.choice(["2893", "2893", "2820", "2018", "2890"]),
        "amount_sek": rng.choice(_AMOUNTS),
        "expense_date": rng.choice(_DATES),
      }
    )
  return rows


def group_cases(rng: random.Random) -> list[dict[str, object]]:
  return [{"args": [_claims(rng)]} for _ in range(1500)]


def _person(rng: random.Random, key: str, total: float) -> dict[str, object]:
  return {
    "key": key,
    "employee_id": None,
    "claimant_name": key,
    "liability_account": "2893",
    "claim_count": 1,
    "claim_ids": [f"{key}-c"],
    "total_sek": total,
    "oldest_expense_date": rng.choice(_DATES),
  }


def match_cases(rng: random.Random) -> list[dict[str, object]]:
  totals = [1596, 1240, 0.3, 2101.77, 0, -10, 99.995, 1596.004]
  cases = []
  for _ in range(1500):
    people = [_person(rng, f"p{i}", rng.choice(totals)) for i in range(rng.randint(0, 4))]
    transactions = []
    for i in range(rng.randint(0, 5)):
      amount = rng.choice([-1596, 1596, -1240, -0.3, -2101.77, -1596.01, -99.995, -100, 0, -1596.004])
      tx: dict[str, object] = {"id": f"tx{i}", "amount": amount}
      roll = rng.random()
      if roll < 0.7:
        tx["currency"] = rng.choice(["SEK", "sek", "EUR", None])
      if rng.random() < 0.7:
        tx["is_business"] = rng.choice([None, None, True, False])
      if rng.random() < 0.7:
        tx["journal_entry_id"] = rng.choice([None, None, "", "je-1"])
      transactions.append(tx)
    cases.append({"args": [transactions, people]})
  return cases


_DESCRIPTORS = [
  None,
  "",
  "GOOGLE WORKSPACE ACME",
  "Google Cloud EMEA",
  "OPENAI  CHATGPT SUBSCR",
  "HETZNER ONLINE GMBH",
  "ICA MAXI",
  "ica nära",
  "MICASA",
  "COOP KONSUM",
  "Coopers",
  "Apotek Hjärtat",
  "ÅHLÉNS CITY",
  "åhléns",
  "Hemköp",
  "HEMKÖP",
  "Clas Ohlson",
  "SYSTEMBOLAGET",
  "JORA RESTAURANG AB",
  "Café Linné",
  "CAFÉ LINNÉ",
  "rest. Pelikan",
  "Restless AB",
  "Bar Central",
  "BARBERSHOP",
  "Sushi Yama",
  "EasyPark",
  "CIRCLE K",
  "Shell Express",
  "SHELLFISH AB",
  "TAXI STOCKHOLM",
  "Uber *Trip",
  "Pressbyrån",
  "PRESSBYRÅN",
  "7-Eleven",
  "iZettle *Kiosk",
  "Skatteverket",
  "SKATT",
  "Lön juni",
  "LÖN",
  "Ränta",
  "Moms Q2",
  "Bankgiro 5555-5551",
  "BG 123-4567",
  "Faktura 4411",
  "POSTIZ",
  "Kortköp HETZNER",
  "Leverantörsfaktura 4411",
]


def next_step_cases() -> list[dict[str, object]]:
  return [{"args": [d]} for d in _DESCRIPTORS]


_IDS = ["9d329d0d-061f-4a", "331ace55-cc90-4b", "abcdef12-3456-7c", "9158cf8d-11de-4d", "je-1", "tx-1", "kort"]


def _claim(rng: random.Random) -> dict[str, object]:
  operation = rng.choice([None, rng.choice(_IDS)])
  claim: dict[str, object] = {"document_id": "doc-1", "operation_id": operation, "transaction_id": rng.choice([None, rng.choice(_IDS)])}
  claim["journal_entry_id"] = rng.choice([None, rng.choice(_IDS)])
  if operation is None and claim["transaction_id"] is None:
    claim["transaction_id"] = rng.choice(_IDS)
  return claim


def warning_cases(rng: random.Random) -> list[dict[str, object]]:
  cases = []
  for _ in range(1000):
    target: dict[str, object] = {}
    if rng.random() < 0.6:
      target["transaction_id"] = rng.choice([*_IDS, ""])
    if rng.random() < 0.5:
      target["journal_entry_id"] = rng.choice([*_IDS, ""])
    cases.append({"args": [[_claim(rng) for _ in range(rng.randint(0, 4))], target]})
  return cases


def record(module: str, export: str, cases: list[dict[str, object]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(SEED)
  record(CANDIDATES, "groupExpenseClaimsByPerson", group_cases(rng), "group_expense_claims_by_person")
  record(CANDIDATES, "matchTransactionsToExpensePayouts", match_cases(rng), "match_transactions_to_expense_payouts")
  record("src/lib/receipt-hunt/agent-worklist.ts", "nextStepKind", next_step_cases(), "next_step_kind")
  record("src/lib/receipt-hunt/document-claims.ts", "sharedDocumentWarning", warning_cases(rng), "shared_document_warning")


if __name__ == "__main__":
  sys.exit(main())
