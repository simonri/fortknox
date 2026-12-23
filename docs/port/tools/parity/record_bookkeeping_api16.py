"""Re-record the parity pins of bookkeeping.api.16 part 1.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api16.py   # writes the *.expected.json.gz files

Covers voucher-display-amount.ts over seeded vouchers of every shape the rule tells apart, and isBankRangeAccount of
transactions/booking-duplicate-detection.ts (banking's, copied for the voucher duplicate check) over every four-digit
account. The grids are fixed or seeded, so a re-record against the same Accounted commit reproduces the files byte for
byte.
"""

import random
import tempfile
from pathlib import Path

from record_bookkeeping_api15 import LIB, record
from record_bookkeeping_delta19_owner_values import OUT

ACCOUNTS = ["1910", "1930", "1940", "1999", "19300", "1686", "1510", "1630", "2440", "2611", "2645", "2890", "3001", "5410", "8410", ""]
AMOUNTS: list[object] = [0, 0, 0, 0.1, 0.2, 100, 250.5, 1.005, 10.075, 0.004, 1234567.89, "0.10", "99.995", "", None, "x"]
SOURCES = ["manual", "bank_transaction", "opening_balance", "storno", None]


def main() -> None:
  rng = random.Random(1601)
  vouchers: list[dict[str, object]] = [{}, {"lines": None}, {"source_type": "manual", "lines": []}]
  for _ in range(3000):
    lines = [
      {"account_number": rng.choice(ACCOUNTS), "debit_amount": debit, "credit_amount": credit}
      for debit, credit in ((rng.choice(AMOUNTS), rng.choice([0, 0, rng.choice(AMOUNTS)])) for _ in range(rng.randint(1, 6)))
    ]
    if rng.random() < 0.5:
      lines = [{**line, "debit_amount": line["credit_amount"], "credit_amount": line["debit_amount"]} if rng.random() < 0.5 else line for line in lines]
    vouchers.append({"source_type": rng.choice(SOURCES), "lines": lines})
  accounts = [f"{n:04d}" for n in range(10_000)] + ["", "191", "19100", "1930 ", " 1930", "193a", "１９３０"]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(f"{LIB}/voucher-display-amount.ts", "voucherDisplayAmount", [[v] for v in vouchers], OUT / "api16_voucher_display_amount.expected.json.gz", tmp)
    record(
      "src/lib/transactions/booking-duplicate-detection.ts",
      "isBankRangeAccount",
      [[a] for a in accounts],
      OUT / "api16_is_bank_range_account.expected.json.gz",
      tmp,
    )


if __name__ == "__main__":
  main()
