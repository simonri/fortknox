"""Record the closing.api.16 (part 1) fixtures from Accounted (PLAN §6.2): the year-end stock count's arithmetic and what its
inventeringslista prints.

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api16_stock_count.py    # writes two .expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

CATEGORIES = ["raw_materials", "supplies", "work_in_progress", "finished_goods", "goods_for_resale"]
STOCK_ACCOUNTS = ["1410", "1419", "1420", "1429", "1440", "1449", "1450", "1459", "1460", "1469"]


def stock_count() -> Iterator[list[object]]:
  rng = random.Random("closing.api.16 stock count")

  def row(category: str) -> dict[str, object]:
    return {
      "category": category,
      "quantity": rng.choice([0, 1, 3, 7, 2.5, 120, round(rng.uniform(0, 5000), 3)]),
      "unit_cost": rng.choice([0, 0.01, 10.01, 13.33, 99.99, 1.005, round(rng.uniform(0, 20_000), 2), round(rng.uniform(0, 10), 3)]),
      "write_down_percent": rng.choice([0, 0, 0, 3, 10, 33.33, 97, 100, 150, -5, round(rng.uniform(0, 100), 2)]),
    }

  for _ in range(3000):
    kinds = rng.sample(CATEGORIES, rng.choice([0, 1, 1, 2, 5]))
    rows = [row(rng.choice(kinds)) for _ in range(rng.choice([1, 2, 4, 9]))] if kinds else []
    held = {account: rng.choice([1, 1, 1, -1]) * rng.choice([0, 100, 0.01, round(rng.uniform(0, 500_000), 2)]) for account in STOCK_ACCOUNTS}
    yield [rows, {account: balance for account, balance in held.items() if rng.random() < 0.4}]


def stock_count_pdf() -> Iterator[list[object]]:
  rng = random.Random("closing.api.16 stock count pdf")

  def listed(count: int) -> dict[str, object]:
    kinds = rng.sample(CATEGORIES, rng.choice([1, 2, 5]))
    rows = [
      {
        "position": position,
        "description": rng.choice(["Kaffe 500 g", "Te", "Skruv M6 <rostfri> & bricka", "Träpanel 22x145 obehandlad, längd 4,8 meter"]),
        "category": rng.choice(kinds),
        "unit": rng.choice([None, "st", "kg"]),
        "quantity": rng.choice([0, 1, 1234.5, 2.125, 100_000]),
        "unit_cost": rng.choice([0, 0.5, 42.5, 1234.56, 1_000_000]),
        "write_down_percent": rng.choice([0, 10, 33.33, 2.5]),
        "value": round(rng.uniform(0, 200_000), 2),
      }
      for position in range(1, count + 1)
    ]
    totals = [
      {"category": kind, "cost": round(rng.uniform(0, 1e6), 2), "write_down": round(rng.uniform(0, 1e4), 2), "value": round(rng.uniform(0, 1e6), 2), "rows": 1}
      for kind in CATEGORIES
      if kind in kinds
    ]
    return {"rows": rows, "totals": totals, "totalValue": round(rng.uniform(0, 1e7), 2)}

  for index, count in enumerate([1, 3, 12, 80, 200]):
    signed = index % 2 == 1
    yield [
      {
        "companyName": None if index == 2 else "Kaffe & Te AB",
        "orgNumber": None if index == 2 else "556677-8899",
        "periodStart": "2026-01-01",
        "periodEnd": "2026-12-31",
        "balanceDate": "2026-12-31",
        "countDate": "2027-01-04" if signed else "2026-12-31",
        "rollForwardNote": "Inleveranser 1-4 januari avräknade.\nUttag tillagda." if signed else None,
        "note": "Lager Malmö" if index != 1 else None,
        **listed(count),
        "signedBy": "Anna Svensson" if signed else None,
        "signedOn": "2027-01-05" if index == 1 else None,
        "generatedAt": "2027-01-06",
      }
    ]


def main() -> None:
  recordings = {"stockCount": stock_count, "stockCountPdf": stock_count_pdf}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      subprocess.run(["node", str(HERE / "run.mjs"), str(HERE / "closing_stock_count_oracle.ts"), export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
