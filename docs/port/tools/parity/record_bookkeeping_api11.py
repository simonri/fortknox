"""Re-record bookkeeping.api.11's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api11.py      # writes the *.expected.json.gz files

Covers lib/core/bookkeeping/result-appropriation-repair.ts' classifyHistoricalResultRepair, straight from its module,
over seeded snapshots: every form (unknown and null included), the skip/manual-review flags, profit and loss, amounts
that drift in doubles (0.1 + 0.2), nets on either side of the half-öre tolerance, offsetting and intervening 2099
activity, string and null amounts as PostgREST returns them; and getHistoricalResultRepairScopeError over every flag
combination. The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

REPAIR = "src/lib/core/bookkeeping/result-appropriation-repair.ts"
SEED = 20261117

FORMS = ("aktiebolag",) * 8 + ("ekonomisk_forening", "ekonomisk_forening", "enskild_firma", "ideell_forening", "handelsbolag", "okänd", None)
AMOUNTS = (125_000, 42_500.25, 0.1, 0.2, 0.3, 0.005, 0.004, 0.006, 1.005, 99.995, 333.33, 0.01, 1e-9, 1_000_000.07)


def _amount(rng: random.Random) -> object:
  value = rng.choice((*AMOUNTS, round(rng.uniform(0, 250_000), rng.choice((0, 2, 3)))))
  return rng.choice((value, value, str(value), None, 0))


def _line(rng: random.Random, entry_id: str) -> dict[str, object]:
  credit = rng.random() < 0.6
  amount = _amount(rng)
  return {"journal_entry_id": entry_id, "debit_amount": 0 if credit else amount, "credit_amount": amount if credit else 0}


def _snapshot(rng: random.Random, n: int) -> dict[str, object]:
  opening = rng.choice(("opening-1", "opening-1", "opening-1", None))
  lines: list[dict[str, object]] = []
  if opening:
    lines += [_line(rng, opening) for _ in range(rng.choice((0, 1, 1, 1, 2)))]
  for k in range(rng.choice((0, 0, 0, 1, 2))):
    lines.append(_line(rng, f"other-{k}"))
  if opening and rng.random() < 0.25:
    # The same amount moved off and on again by later entries: the net still matches.
    amount = _amount(rng)
    lines += [
      {"journal_entry_id": "later-debit", "debit_amount": amount, "credit_amount": 0},
      {"journal_entry_id": "later-credit", "debit_amount": 0, "credit_amount": amount},
    ]
  if opening and lines and rng.random() < 0.15:
    # A later entry that disposed of the whole result: the current 2099 balance nets to zero.
    first = lines[0]
    lines.append({"journal_entry_id": "disposition", "debit_amount": first["credit_amount"], "credit_amount": first["debit_amount"]})
  if opening and rng.random() < 0.2:
    # A current balance a hair off the opening amount: either side of the half-öre tolerance.
    lines.append({"journal_entry_id": opening, "debit_amount": rng.choice((0.004, 0.005, 0.0051, 0.006)), "credit_amount": 0})
  flags = rng.random() < 0.7
  return {
    "companyId": "company-1",
    "periodId": f"period-{n}",
    "periodName": "2025",
    "periodStart": "2025-01-01",
    "entityType": rng.choice(FORMS),
    "isClosed": not flags and rng.random() < 0.3,
    "lockedAt": None if flags or rng.random() < 0.6 else "2025-06-01T00:00:00Z",
    "openingBalanceEntryId": opening,
    "openingBalanceEntryValid": flags or rng.random() < 0.5,
    "openingBalanceVoucherLabel": rng.choice(("A1", "IB3", None)),
    "requiredAccountsActive": flags or rng.random() < 0.5,
    "existingPostedAppropriation": not flags and rng.random() < 0.2,
    "resultAccountLines": lines,
  }


def main() -> None:
  rng = random.Random(SEED)
  record("classifyHistoricalResultRepair", [[_snapshot(rng, n)] for n in range(600)], "api11_classify_historical_result_repair.expected.json.gz", REPAIR)
  scopes = []
  for commit, company, period, user in itertools.product((False, True), (None, "", "company-1"), (None, "", "period-1"), (None, "", "user-1")):
    scope: dict[str, object] = {"commit": commit}
    for key, value in (("companyId", company), ("periodId", period), ("userId", user)):
      if value is not None:
        scope[key] = value
    scopes.append([scope])
  record("getHistoricalResultRepairScopeError", scopes, "api11_repair_scope_error.expected.json.gz", REPAIR)


if __name__ == "__main__":
  main()
