"""Re-record the parity pins of bookkeeping.api.16 part 3.

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api16_part3.py   # writes the *.expected.json.gz files

Covers correction-shape.ts negatesOriginal over seeded pairs of verifikat (swapped, split, nudged by öre and half öre,
or unrelated), and the source type lists of correction-paths.ts and date-fixed-source-types.ts. The cases are seeded, so
a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import tempfile
from pathlib import Path

from record_bookkeeping_api15 import record
from record_bookkeeping_delta19_owner_values import OUT

ACCOUNTS = ["1930", "2440", "2640", "5410", "6570"]
AMOUNTS: list[object] = [0.01, 0.1, 0.2, 1.005, 10.075, 33.33, 100, 100.001, 99.995, 250.5, "100.00", "1.005", 1234567.89, None, "", "x"]


def swapped(rng: random.Random, lines: list[dict[str, object]]) -> list[dict[str, object]]:
  out: list[dict[str, object]] = []
  for line in lines:
    debit, credit = line["credit_amount"], line["debit_amount"]
    if isinstance(debit, int | float) and debit > 1 and rng.random() < 0.3:
      part = round(debit * 0.6, 2)
      out += [{**line, "debit_amount": part, "credit_amount": credit}, {**line, "debit_amount": round(debit - part, 3), "credit_amount": 0}]
    else:
      out.append({**line, "debit_amount": debit, "credit_amount": credit})
  if rng.random() < 0.4:
    nudged = rng.choice(out)
    side = rng.choice(["debit_amount", "credit_amount"])
    if isinstance(nudged[side], int | float):
      nudged[side] = nudged[side] + rng.choice([0.001, 0.004, 0.005, 0.01, 1])  # type: ignore[operator]
  if rng.random() < 0.2:
    out.append({"account_number": rng.choice(ACCOUNTS), "debit_amount": rng.choice([0, 0.004, 0.01, 20]), "credit_amount": 0})
  rng.shuffle(out)
  return out


def main() -> None:
  rng = random.Random(1603)

  def voucher() -> list[dict[str, object]]:
    lines = []
    for _ in range(rng.randint(1, 4)):
      amount, debit = rng.choice(AMOUNTS), rng.random() < 0.5
      lines.append({"account_number": rng.choice(ACCOUNTS), "debit_amount": amount if debit else 0, "credit_amount": 0 if debit else amount})
    return lines

  cases: list[list[object]] = [[[], []], [[], voucher()], [voucher(), []], [[{"account_number": "1930"}], [{"account_number": "1930"}]]]
  for i in range(4000):
    original = voucher()
    cases.append([voucher() if i % 8 == 0 else swapped(rng, original), original])
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record("src/lib/core/bookkeeping/correction-shape.ts", "negatesOriginal", cases, OUT / "api16_negates_original.expected.json.gz", tmp)
    record("parity:bookkeeping_api16_part3_oracle.ts", "sourceListsCase", [[]], OUT / "api16_correction_source_lists.expected.json.gz", tmp)


if __name__ == "__main__":
  main()
