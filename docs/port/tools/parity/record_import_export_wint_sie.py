"""Record the parity fixture of the SIE file rendered from WINT's ledger (PLAN 6.2; import_export.api.05).

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_import_export_wint_sie.py  # writes import_export/render_wint_sie.expected.json.gz

The TS is import_export_wint_sie_oracle.ts#renderYears, the Python api.migration_providers.wint_sie_builder. Deterministic: a
re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/render_wint_sie.expected.json.gz"

ACCOUNTS = [1510, 1930, 2099, 2440, 2611, 2641, 3010, 4010, 5410, 8999]
TEXTS = ["Kundfaktura 1007", 'Inbetalning "1007"', "Rad\r\n\ntvå", "C:\\sökväg", "", None]
AMOUNTS = [0.005, 1.005, 10.075, 0.1, 0.2, 100, 1250, 99.99, 12345.67, 0.3]
DIMENSIONS = [
  {"Type": "Project", "ShortName": "P01", "Name": "Projekt Alpha"},
  {"Type": "Project", "ShortName": "P2", "Name": ""},
  {"Type": "CostCenter", "ShortName": "", "Id": 12},
  {"Type": "Customer", "ShortName": " 77 ", "Name": 'AB "Kund"', "Id": 3},
  {"Type": "Employee", "Id": 0},
  {"Type": "Supplier", "Name": "Utan nummer"},
  {"Type": "Tag", "ShortName": "ignoreras"},
]


def voucher(rng: random.Random, year: int, number: int) -> dict[str, object]:
  day = f"{year}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}T00:00:00"
  lines: list[dict[str, object]] = []
  for _ in range(rng.randint(0, 3)):
    amount = rng.choice(AMOUNTS) * rng.choice([1, -1])
    for account, signed in ((rng.choice(ACCOUNTS), amount), (rng.choice(ACCOUNTS), -amount)):
      line: dict[str, object] = {"AccountNumber": account, "Amount": signed, "Text": rng.choice(TEXTS)}
      if rng.random() < 0.4:
        line["BookingDate"] = rng.choice([day, f"{year}-12-31T00:00:00"])
      if rng.random() < 0.5:
        line["Dimensions"] = rng.sample(DIMENSIONS, rng.randint(0, 3))
      lines.append(line)
  if lines and rng.random() < 0.01:
    lines[0]["AccountNumber"] = None
  row = {"SeriesShortName": rng.choice(["A", "A", "B", "", None]), "Number": number, "BookingDate": day, "Text": rng.choice(TEXTS), "Transactions": lines}
  if rng.random() < 0.01:
    row["BookingDate"] = None
  return row | ({"Deleted": True} if rng.random() < 0.15 else {})


def case(rng: random.Random, size: int) -> list[object]:
  accounts = [
    {"Number": number, "Name": rng.choice([f"Konto å{number}", "", None]), "SRU": rng.choice([7281, 0, None]), "Ib": rng.choice([0, None, 1000, -250.505, 0.004])}
    for number in rng.sample(ACCOUNTS, rng.randint(0, len(ACCOUNTS)))
  ]
  years = [2023, 2024, 2025, 2026]
  vouchers = {str(year): [voucher(rng, year, rng.randint(1, 99)) for _ in range(rng.randint(0, size))] for year in years if rng.random() < 0.85}
  return [accounts, vouchers, rng.choice(years), sorted(rng.sample(years, rng.randint(1, 4))), rng.choice(["556699-0011", None])]


def main() -> None:
  rng = random.Random(20261228)
  cases = [case(rng, 5) for _ in range(150)]
  # More deleted vouchers than the file names.
  deleted = [{"SeriesShortName": "B", "Number": n, "BookingDate": "2026-01-01", "Deleted": True} for n in range(1, 53)]
  cases.append([[], {"2026": deleted}, 2026, [2026], None])
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    command = ["node", str(HERE / "run.mjs"), "parity:import_export_wint_sie_oracle.ts", "renderYears", str(inputs), "--out", str(OUT)]
    subprocess.run(command, check=True, env=dict(os.environ))


if __name__ == "__main__":
  main()
