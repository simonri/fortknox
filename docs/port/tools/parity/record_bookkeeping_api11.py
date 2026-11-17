"""Re-record bookkeeping.api.11's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api11.py      # writes the *.expected.json.gz files

Covers lib/core/bookkeeping/result-appropriation-repair.ts' classifyHistoricalResultRepair, straight from its module,
over seeded snapshots: every form (unknown and null included), the skip/manual-review flags, profit and loss, amounts
that drift in doubles (0.1 + 0.2), nets on either side of the half-öre tolerance, offsetting and intervening 2099
activity, string and null amounts as PostgREST returns them; and getHistoricalResultRepairScopeError over every flag
combination; and prior-result-guard.ts' six pure money exports (ported early by bookkeeping.api.01 to
api/bookkeeping/prior_result.py): resultAccountLeftover and resultAccountResidual over seeded trial-balance rows (the
2099/2069 Årets resultat accounts against 2098/2091/2010 and the 899x hand-closing accounts, nets around the half-öre
tolerance, double drift), remainingCarry, overMovedCarry and overDisposedAmount over a grid of carries and hand-booked
nets (sign flips, exact and near cancellation, more than the carry moved), and movedOffCarry over seeded entries (the
omföring, hand dispositions, the not-a-disposition source types opening_balance / year_end / storno, string amounts,
profit and loss carries). The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

REPAIR = "src/lib/core/bookkeeping/result-appropriation-repair.ts"
GUARD = "src/lib/core/bookkeeping/prior-result-guard.ts"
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


GUARD_AMOUNTS = (0, 0.1, 0.2, 0.3, 0.004, 0.005, 0.0049, 0.0051, 0.006, 0.01, 1.005, 99.995, 333.33, 42_500.25, 125_000, 1e-9)
GUARD_ACCOUNTS = ("2099", "2099", "2069", "2069", "2098", "2091", "2068", "2067", "2010", "8999", "8990", "8995", "8989", "89901", "9000", "1930")


def _guard_amount(rng: random.Random) -> float:
  return rng.choice((*GUARD_AMOUNTS, round(rng.uniform(0, 250_000), rng.choice((0, 2, 3)))))


def _tb_rows(rng: random.Random, result_account: str) -> list[dict[str, object]]:
  rows = []
  for _ in range(rng.choice((0, 1, 2, 3, 4, 5))):
    debit, credit = _guard_amount(rng), _guard_amount(rng)
    if rng.random() < 0.4:
      # A balance a hair either side of zero: closing credit minus closing debit around the half-öre tolerance.
      credit = debit + rng.choice((0, 0.004, 0.005, -0.005, 0.0051, -0.006, 0.1 + 0.2 - 0.3))
    rows.append({"account_number": rng.choice(GUARD_ACCOUNTS), "closing_debit": debit, "closing_credit": credit})
  if rows and rng.random() < 0.6:
    # Most trial balances carry the form's own result account.
    rows[rng.randrange(len(rows))]["account_number"] = result_account
  return rows


def _tb_case(rng: random.Random) -> list[object]:
  account = rng.choice(("2099", "2069", "2010"))
  return [_tb_rows(rng, account), account]


CARRIES = (0, 0.004, -0.004, 0.005, -0.005, 0.0049, 0.0051, 0.1 + 0.2, -(0.1 + 0.2), 1.005, 42_500.25, -42_500.25, 125_000, -125_000, 1e-9)


def _hand_nets(ib: float) -> list[float]:
  return [0, -ib, -ib + 0.004, -ib - 0.004, -ib + 0.006, -ib - 0.006, -ib / 2, -2 * ib, ib, -0.1, 0.1, -0.2 - 0.1, 50_000.5, -50_000.5]


def _carry_entry(rng: random.Random, n: int, accounts: tuple[str, str, str]) -> dict[str, object]:
  result, prior, retained = accounts
  lines = []
  for _ in range(rng.choice((1, 2, 2, 3, 4, 5))):
    amount: object = _guard_amount(rng)
    if rng.random() < 0.3:
      amount = str(amount)  # numeric text, as PostgREST returns it
    debit = rng.random() < 0.5
    other = "2099" if result == "2069" else "2069"
    lines.append({
      "account_number": rng.choice((result, result, result, result, prior, prior, retained, other, "1930", "8999")),
      "debit_amount": amount if debit else 0,
      "credit_amount": 0 if debit else amount,
    })
  source = rng.choice((None, None, "manual", "result_appropriation", "result_appropriation", "opening_balance", "year_end", "storno", "", "bank_transaction"))
  return {"sourceType": source, "voucher": f"A{n}", "lines": lines}


def _guard(rng: random.Random) -> None:
  record("resultAccountLeftover", [_tb_case(rng) for _ in range(400)], "api11_result_account_leftover.expected.json.gz", GUARD)
  record("resultAccountResidual", [_tb_case(rng) for _ in range(400)], "api11_result_account_residual.expected.json.gz", GUARD)
  pairs: list[list[object]] = [[ib, hand] for ib in CARRIES for hand in _hand_nets(ib)]
  pairs += [[rng.choice(CARRIES), round(rng.uniform(-250_000, 250_000), rng.choice((0, 2, 3)))] for _ in range(100)]
  record("remainingCarry", pairs, "api11_remaining_carry.expected.json.gz", GUARD)
  record("overMovedCarry", pairs, "api11_over_moved_carry.expected.json.gz", GUARD)
  signals = (0, 0.01, -0.01, 0.3, -0.3, 0.1 + 0.2, -(0.1 + 0.2), 500, -500, 42_500.25, -42_500.25, 125_000, -125_000)
  record("overDisposedAmount", [[a, b] for a in signals for b in signals], "api11_over_disposed_amount.expected.json.gz", GUARD)
  forms = (("2099", "2098", "2091"), ("2069", "2068", "2067"))
  moved = []
  for _ in range(400):
    accounts = rng.choice(forms)
    entries = [_carry_entry(rng, n, accounts) for n in range(rng.choice((0, 1, 2, 3, 3, 5, 5)))]
    disposition = rng.choice((list(accounts[1:]), list(accounts[1:]), list(accounts[1:]), [accounts[2]], []))
    ib = rng.choice(CARRIES) if rng.random() < 0.5 else round(rng.uniform(-250_000, 250_000), 2)
    moved.append([entries, accounts[0], disposition, ib])
  record("movedOffCarry", moved, "api11_moved_off_carry.expected.json.gz", GUARD)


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
  _guard(random.Random(SEED + 1))


if __name__ == "__main__":
  main()
