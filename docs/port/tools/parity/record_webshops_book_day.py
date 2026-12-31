"""Record the webshop day booking fixture from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_book_day.py   # writes webshops/dayBooking"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"

ACCOUNTS = ["1686", "1930", "3001", "3002", "3106", "2611", "2621", "3740"]
AMOUNTS = [0, 0.1, 0.2, 1.005, 10.075, 100, 125, 2.675]
RATES = [11.55, 10.9455, 1.0725, 0.98665, None]


def amount(rng: random.Random) -> float:
  return rng.choice(AMOUNTS) if rng.random() < 0.3 else round(rng.uniform(0, 20_000), 2)


def order(rng: random.Random, number: int) -> dict[str, Any]:
  refund = rng.random() < 0.3
  sign = -1 if refund else 1
  foreign = rng.random() < 0.3
  total = sign * amount(rng)
  return {
    "row_type": "refund" if refund else "order",
    "order_number": f"#{number}",
    "order_date": "2026-10-13",
    "paid_date": rng.choice(["2026-10-14", None]),
    "customer_country": rng.choice(["SE", "de", None, ""]),
    "currency": rng.choice(["EUR", "nok"]) if foreign else rng.choice(["SEK", "sek"]),
    "total": total,
    "total_tax": round(total / 5, 3),
    "total_sek": rng.choice([None, sign * amount(rng)]),
    "exchange_rate": rng.choice(RATES),
  }


def lines(rng: random.Random) -> list[dict[str, Any]]:
  """An order's lines, in whole öre as buildOrderBooking answers them."""
  sides = [(rng.choice(ACCOUNTS), rng.random() < 0.5, round(amount(rng), 2)) for _ in range(rng.randint(2, 5))]
  return [{"account_number": account, "debit_amount": value if debit else 0, "credit_amount": 0 if debit else value} for account, debit, value in sides]


def case(rng: random.Random) -> list[Any]:
  count = rng.choice([1, 2, 5, 20])
  return [[order(rng, number) for number in range(count)], [lines(rng) for _ in range(count)]]


def main() -> None:
  rng = random.Random(20261014)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": case(rng)} for _ in range(1500)]}))
    out = OUT / "dayBooking.expected.json.gz"
    subprocess.run(
      ["node", str(HERE / "run.mjs"), "parity:webshops_book_day_oracle.ts", "dayBooking", str(inputs), "--out", str(out), "--conditions", "react-server"],
      check=True,
    )


if __name__ == "__main__":
  main()
