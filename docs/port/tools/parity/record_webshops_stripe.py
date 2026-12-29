"""Record the Stripe balance-transaction mapping fixture from Accounted (PLAN §6.2), on seeded transactions.

docs/port/tools/parity/setup.sh                            # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_stripe.py   # writes webshops/stripeRows"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops/stripeRows.expected.json.gz"
SALES = ["charge", "payment"]
REFUNDS = ["refund", "payment_refund", "payment_failure_refund"]
OTHERS = ["payout", "adjustment", "stripe_fee", "stripe_fx_fee", "tax", "payout_cancel", "transfer"]
COUNTRIES = ["SE", "de", " no ", "USA", "Å1", "", None]
TEXTS = ["Anna Andersson", "  Lab AB ", "   ", "", None]
START, END = 1_735_600_000, 1_798_800_000


def source(rng: random.Random, kind: str, n: int) -> Any:
  if rng.random() < 0.1:
    return rng.choice([None, "", f"src_{n}"])
  if kind == "payout":
    return {"id": f"po_{n}", "object": "payout"}
  if kind in REFUNDS:
    return {"id": f"re_{n}", "object": "refund", "payment_intent": f"pi_{n}"}
  if kind not in SALES:
    return {"id": f"x_{n}", "object": "transfer"}
  charge: dict[str, Any] = {"id": f"ch_{n}", "object": "charge", "description": rng.choice(TEXTS)}
  if rng.random() < 0.9:
    charge["billing_details"] = {"name": rng.choice(TEXTS), "address": rng.choice([None, *({"country": c} for c in COUNTRIES)])}
  if rng.random() < 0.8:
    charge["payment_method_details"] = rng.choice([{"type": "klarna"}, *({"type": "card", "card": {"country": c}} for c in COUNTRIES)])
  return charge


def transaction(rng: random.Random, n: int) -> dict[str, Any]:
  kind = rng.choice([*SALES * 3, *REFUNDS, *OTHERS])
  currency = rng.choice(["sek"] * 6 + ["SEK", "usd", "eur"])
  amount = rng.randint(0, rng.choice([300, 50_000, 90_000_000]))
  fee = rng.choice([0, rng.randint(1, max(1, amount // 10))])
  day = rng.randint(START // 86_400, END // 86_400) * 86_400
  row: dict[str, Any] = {
    "id": f"txn_{n}", "type": kind, "amount": amount if kind in SALES else -amount, "fee": fee, "currency": currency,
    # Around both of Sweden's midnights, 22:00Z and 23:00Z.
    "created": day + rng.choice([rng.randint(0, 86_399), 79_199, 79_200, 82_799, 82_800]),
    "description": rng.choice(["STRIPE PAYOUT", "Automatic Taxes (2026-07-26)", "", None]), "source": source(rng, kind, n),
  }  # fmt: skip
  if rng.random() < 0.3:
    row["reporting_category"] = rng.choice(["dispute", "charge"])
  if rng.random() < 0.7:
    tax = rng.choice([0, fee, rng.randint(0, fee)])
    row["fee_details"] = [
      {"amount": fee - tax, "currency": currency, "type": "stripe_fee"},
      {"amount": tax, "currency": rng.choice([currency] * 5 + [currency.upper(), "chf"]), "type": "withheld_tax"},
    ]
  return row


def main() -> None:
  rng = random.Random(20261229)
  options: list[dict[str, bool]] = [
    {},
    {},
    {"managedPayments": True},
    {"managedPayments": False, "keepFeeWhole": True},
    {"managedPayments": True, "keepFeeWhole": True},
  ]
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": [transaction(rng, n), rng.choice(options)]} for n in range(3000)]}))
    subprocess.run(
      ["node", str(HERE / "run.mjs"), "parity:webshops_stripe_oracle.ts", "stripeRows", str(inputs), "--out", str(OUT), "--conditions", "react-server"],
      check=True,
    )


if __name__ == "__main__":
  main()
