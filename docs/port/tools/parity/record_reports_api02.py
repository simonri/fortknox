"""Records the momsdeklaration's filed amounts and files (reports.api.02) against Node (reports_api02_oracle.ts):

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_api02.py       # writes tests/parity/reports/vat_filing.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261225)

RUTOR = [f"ruta{n:02d}" for n in (5, 6, 7, 8, 10, 11, 12, *range(20, 25), 30, 31, 32, *range(35, 43), 48, 49, 50, 60, 61, 62)]
ORG_NUMBERS = ["556000-0175", "5560000175", "165560000175", "198001011234", "800101-1234", "12345", "", "5560000176", "835560000175"]
PERIOD_ENDS = ["2026-01-31", "2025-06-30", "2026-12-31", "2025-3", "2025-13-31", "20260331"]


def amount() -> float:
  return rng.choice([0, 0, 0, rng.randint(-99, 99) / 100, rng.randint(-5_000_000, 90_000_000) / 100, float(rng.randint(-900, 90_000))])


def vat_filing_case(number: int) -> list[Any]:
  # The ruta 49 of the declaration itself is never read: every case carries one that would show.
  rutor = {**{ruta: amount() for ruta in RUTOR}, "ruta49": 987654.32}
  options = {"orgNumber": rng.choice(ORG_NUMBERS[: 3 if number % 2 else None]), "periodEnd": rng.choice(PERIOD_ENDS[: 3 if number % 2 else None])}
  return [rutor, options]


def record(tmp: Path, export: str, args: list[list[Any]], out: Path) -> None:
  fixture = tmp / f"{export}.json"
  fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
  command = ["node", str(HERE / "run.mjs"), "parity:reports_api02_oracle.ts", export, str(fixture), "--out", str(out)]
  subprocess.run(command, check=True)


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "vatFiling", [vat_filing_case(n) for n in range(160)], OUT / "vat_filing.expected.json.gz")


if __name__ == "__main__":
  main()
