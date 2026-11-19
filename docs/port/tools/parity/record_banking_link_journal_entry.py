"""Re-record banking.api.02's link-journal-entry parity fixture from Accounted (PLAN §6.2, the invoice ledger update).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_link_journal_entry.py     # writes link_journal_entry_ledger.expected.json.gz

Covers, through banking_link_journal_entry_oracle.ts (linkTransactionToJournalEntry's own statements): newPaidAmount
(Math.round((paid || 0 + amount) * 100) / 100), currentRemaining (the stored remaining_amount, else total - paid),
newRemaining clamped at 0, isFullyPaid / newStatus and the invoice.paid paymentAmount (roundOre(newPaid - paid)), over
seeded amounts, prior payments (null, 0, thirds, near the total), remaining amounts (null, exact, drifted, negative)
and totals: exact settles, overpayments, partials, .xx5 ties, double drift and negative bank lines. The inputs are
seeded, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
ORACLE = "parity:banking_link_journal_entry_oracle.ts"
SEED = 20261119


def _money(rng: random.Random) -> float:
  kind = rng.randrange(6)
  if kind == 0:
    return rng.randint(1, 10**7) / 100
  if kind == 1:
    return float(rng.randint(1, 100000))
  if kind == 2:
    return rng.choice((0.1, 0.2, 0.3, 1.005, 2.675, 10.075, 99.995, 0.005, 0.015, 1234.565))
  if kind == 3:
    return rng.randint(1, 10**6) / 1000
  if kind == 4:
    return rng.choice((33.33, 66.67, 100.01, 0.01, 1e-9))
  return rng.randint(1, 10**12) / 100


def _case(rng: random.Random) -> list[object]:
  total = _money(rng)
  paid = rng.choice((None, 0, 0, round(total / 3, 2), total / 3, round(total - 0.01, 2), round(total * 0.5, 2), 0.1, total))
  prior = paid or 0
  remaining = rng.choice(
    (
      None,
      None,
      round(total - prior, 2),
      total - prior,
      round(total - prior + rng.choice((0.004, -0.004, 0.005, -0.005, 0.01)), 3),
      -0.5,
      0,
      total,
    )
  )
  owed = remaining if remaining is not None else total - prior
  shape = rng.randrange(7)
  if shape == 0:
    amount = owed  # settles exactly
  elif shape == 1:
    amount = round(owed + rng.choice((0.01, -0.01, 0.005, -0.005, 0.004, 1, -1, 0.3)), 3)
  elif shape == 2:
    amount = round(owed * rng.choice((0.25, 0.5, 0.9999, 1.5)), 2)
  elif shape == 3:
    amount = -_money(rng)
  elif shape == 4:
    amount = rng.choice((0.1, 0.2, 0.7, -0.0, 0.0, 0.004, -0.004))
  else:
    amount = _money(rng)
  return [amount, paid, remaining, total]


def encode(value: object) -> object:
  if isinstance(value, float) and value == 0 and str(value).startswith("-"):
    return {"$num": "-0"}
  return value


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  cases = [[encode(a) for a in _case(rng)] for _ in range(3000)]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  subprocess.run(["node", str(RUN), ORACLE, "invoiceLedgerUpdate", f.name, "--out", str(BANKING / "link_journal_entry_ledger.expected.json.gz")], check=True)


if __name__ == "__main__":
  main()
