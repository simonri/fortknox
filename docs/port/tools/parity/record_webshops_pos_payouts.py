"""Record the point-of-sale payout fixtures from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_pos_payouts.py   # writes webshops/posPayoutMatches and posRowWording"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"
START = date(2026, 9, 28)

WORDS = ["Insättning", "SWISH", "swish", "swishad", "REF2610070AB1CD", "Kalle", "AB", "Café", "4455-1234", "kortköp", "från", "Via", "+46700000000", "åäö", "öl", "Bg", "x", "ŁÓDŹ", "swish_1", "日本語", "e\u0301te\u0301"]
STAMPS = [
  None, "", "2026-10-06T23:30:00Z", "2026-10-06T21:59:59Z", "2026-10-06T22:00:00z", "2026-10-07T00:40:00", "2026-10-05T23:59:59", "2026-10-08T00:10:00",
  "2026-10-06T12:14:00+02:00", "2026-10-06T23:14:00-0500", " 2026-10-06T23:30:00Z ", "2026-10-06", "2026-10-07", "2026-13-45T10:00:00", "2026-13-45T10:00:00Z",
  "igår", "igår+02:00", "2026-10-06 23:30:00+00:00", "+275760-09-13T00:00:00Z", "2026-10-06T24:00:00Z",
]  # fmt: skip


def iso(offset: int) -> str:
  return (START + timedelta(days=offset)).isoformat()


def scene(rng: random.Random) -> dict[str, Any]:
  """A till's fortnight: days, receipts, the rows they arrive as (tails, weekends, bookings) and noise."""
  connections = ["conn-a", "conn-b"][: rng.choice([1, 1, 2])]
  card_days, receipts, rows = [], [], []

  def add(amount: float, offset: int, **row: Any) -> None:
    rows.append({"id": f"tx-{rng.randint(0, 10**6):06d}", "date": iso(offset), "amount": round(amount, 2), "booked": rng.random() < 0.3, **row})

  for connection in connections:
    waiting = 0.0
    length = rng.choice([1, 4, 9, 14])
    for n in range(length):
      day = {"day_id": f"{connection}-{n}", "connection_id": connection, "business_date": iso(n)}
      card = rng.choice([0, 100, 10_000, round(rng.uniform(500, 20_000), 2), round(rng.uniform(500, 20_000), 3)])
      card_days.append({**day, "card": card})
      waiting += card
      if rng.random() < 0.75 and waiting:
        paid = waiting * rng.choice([0.98, 0.991, 0.994, 1, 1.005, 1.01, rng.uniform(0.96, 1.05)])
        add(paid, n + rng.choice([1, 1, 1, 3, 5, 6]), swish=rng.random() < 0.2, card=rng.random() < 0.95)
        waiting = max(waiting - paid, 0) if rng.random() < 0.7 else 0.0
      for number in range(rng.choice([0, 1, 3])):
        amount = rng.choice([80, 145.5, 200, 0, 1.005])
        paid_on = n + rng.choice([0, 0, 1])
        receipts.append({**day, "number": str(rng.randint(1, 12)) + str(number), "paid_on": iso(paid_on), "amount": amount})
        if rng.random() < 0.8:
          add(amount, paid_on + rng.choice([-1, 0, 0, 0, 1, 2, 3, 5, 6]), swish=rng.random() < 0.95, card=rng.random() < 0.1)
  for _ in range(rng.choice([0, 1, 3])):
    add(rng.choice([80, 9_910, 5_000, 0]), rng.randint(0, 15), swish=rng.random() < 0.5, card=rng.random() < 0.5)
  for part in (card_days, receipts, rows):
    rng.shuffle(part)
  return {"cardDays": card_days, "receipts": receipts, "rows": rows}


def wording(rng: random.Random) -> list[Any]:
  row = {
    "text": rng.choice([" ", "  ", ",", "/"]).join(rng.choices(WORDS, k=rng.choice([0, 1, 2, 3]))),
    "merchant_name": rng.choice([None] * 6 + ["", " \u00a0", "Café Exempel"]),
    "transaction_method": rng.choice([None, "swish", "transfer", "card"]),
  }
  return [row, rng.choice(STAMPS)]


def record(export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    out = OUT / f"{export}.expected.json.gz"
    subprocess.run(
      ["node", str(HERE / "run.mjs"), "parity:webshops_pos_payouts_oracle.ts", export, str(inputs), "--out", str(out), "--conditions", "react-server"],
      check=True,
    )


def main() -> None:
  rng = random.Random(20261231)
  record("posPayoutMatches", [[scene(rng)] for _ in range(2000)])
  record("posRowWording", [wording(rng) for _ in range(2000)])


if __name__ == "__main__":
  main()
