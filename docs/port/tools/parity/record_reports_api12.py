"""Records eu-trade.ts and credit-note-settlement.ts (reports.api.12) against Node (reports_api12_oracle.ts):

  docs/port/tools/parity/setup.sh                            # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_api12.py  # writes eu_trade and credit_used.expected.json.gz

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
rng = random.Random(20261228)

RUTOR = [f"ruta{n}" for n in (20, 21, 22, 23, 24, 35, 36, 37, 38, 39, 41, 50)]
CURRENCIES = ["SEK", "SEK", "SEK", "EUR", "JPY", "USD", None]
RATES = [None, 0, 0.07123456, 10.9871, 11, 11.428571]
DATES = ["2026-08-01", "2026-09-01", "2026-09-05", "2026-09-10"]


def amount(top: int = 50_000_000) -> float:
  return rng.choice([rng.randint(1, top) / 100, float(rng.randint(1, top // 100))])


def eu_trade_case() -> list[Any]:
  signed = {ruta: rng.choice([1, 1, -1]) * amount(rng.choice([150, 100_000, 900_000_000])) for ruta in RUTOR}
  return [{ruta: value if rng.random() < 0.4 else 0 for ruta, value in signed.items() if rng.random() < 0.95}]


def link(own: str) -> dict[str, Any]:
  return {
    "invoice_id": rng.choice(["inv-a", "inv-b", "inv-c", own]),
    "journal_entry_id": "je",
    "amount": amount(),
    "currency": rng.choice(CURRENCIES),
    "payment_exchange_rate": rng.choice([None, None, None, 11.428571]),
    "payment_date": rng.choice(DATES),
    "invoice": rng.choice([None, *({"invoice_date": day} for day in DATES)]),
  }


def credit_case() -> list[Any]:
  rows = [
    {
      "id": f"doc-{n}",
      "total": rng.choice([-1, -1, -1, 1]) * amount(),
      "currency": rng.choice(CURRENCIES),
      "exchange_rate": rng.choice(RATES),
      "journal_entry_id": rng.choice([None, *(f"je-{k}" for k in range(8))]),
      "credit_links": rng.choice([None, [link(f"doc-{n}") for _ in range(rng.randint(0, 4))]]),
    }
    for n in range(rng.randint(1, 4))
  ]
  return [rows, *([rng.choice(DATES)] if rng.random() < 0.5 else [])]


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}, ensure_ascii=False))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_api12_oracle.ts", function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  record("euTrade", [eu_trade_case() for _ in range(400)], "eu_trade.expected.json.gz")
  record("creditUsed", [credit_case() for _ in range(800)], "credit_used.expected.json.gz")


if __name__ == "__main__":
  main()
