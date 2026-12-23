"""Re-record the parity pin of bookkeeping.api.17 part 1.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api17.py  # writes the *.expected.json.gz file

Covers storno-target.ts correctionDateInFirstOpenPeriod: the day and year a rättelsepost lands on, over seeded runs of
open, closed and locked fiscal years (calendar and broken, with years missing, in any order), lock dates and todays.
The cases are seeded, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import random
import tempfile
from datetime import date, timedelta
from pathlib import Path

from record_bookkeeping_api15 import record
from record_bookkeeping_delta19_owner_values import OUT


def main() -> None:
  rng = random.Random(1701)

  def years() -> list[dict[str, object]]:
    month = rng.choice([1, 1, 5, 7])
    out: list[dict[str, object]] = []
    for year in range(2023, 2028):
      if rng.random() < 0.12:
        continue
      state = rng.choice(["open", "closed", "locked"])
      out.append(
        {
          "id": f"fp-{year}",
          "period_start": date(year, month, 1).isoformat(),
          "period_end": (date(year + 1, month, 1) - timedelta(days=1)).isoformat(),
          "is_closed": state == "closed",
          "locked_at": "2026-02-01T00:00:00Z" if state != "open" and rng.random() < 0.9 else None,
        }
      )
    if rng.random() < 0.3:
      rng.shuffle(out)
    return out

  def day() -> str:
    if rng.random() < 0.3:
      return rng.choice(["2023-12-31", "2024-01-01", "2024-02-29", "2024-12-31", "2025-01-01", "2025-04-30", "2025-05-01", "2025-06-30", "2026-12-31"])
    return (date(2023, 1, 1) + timedelta(days=rng.randint(0, 1900))).isoformat()

  cases: list[list[object]] = [[day(), day(), None if rng.random() < 0.4 else day(), years()] for _ in range(3000)]
  with tempfile.TemporaryDirectory() as directory:
    record(
      "src/lib/core/bookkeeping/storno-target.ts",
      "correctionDateInFirstOpenPeriod",
      cases,
      OUT / "api17_correction_date.expected.json.gz",
      Path(directory),
    )


if __name__ == "__main__":
  main()
