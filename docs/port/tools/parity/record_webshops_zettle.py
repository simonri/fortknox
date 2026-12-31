"""Record the Zettle purchase-mapping fixture from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_zettle.py    # writes webshops/zettleRows"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops/zettleRows.expected.json.gz"

RATES = [25, 25, 25, 12, 6, 0, 25.5, 7.7]
TENDERS = ["IZETTLE_CARD"] * 6 + ["IZETTLE_CASH", "SWISH", "KLARNA", "IZETTLE_CARD_ONLINE", "IZETTLE_INVOICE", "GIFTCARD", "STORE_CREDIT", "OKÄND", "", None]
STAMPS = ["{d}T{t}.000+0000", "{d}T{t}.123+0000", "{d}T{t}Z", "{d}T{t}.5Z", "{d}T{t}+0200", "{d}T{t}-05:00", "{d}", "igar", "{d}Tnope"]


def rounded(value: float) -> int:
  return int(abs(value) + 0.5) * (1 if value >= 0 else -1)


def product(rng: random.Random, sign: int, grouped: dict[str, int]) -> tuple[dict[str, Any], int]:
  """A product row and its gross in minor units, its VAT added to `grouped`."""
  rate = rng.choice(RATES)
  gross = sign * rng.randint(0, rng.choice([300, 9_000, 900_000]))
  net = rounded(gross / (1 + rate / 100))
  if rate:
    grouped[f"{rate:.1f}"] = grouped.get(f"{rate:.1f}", 0) + gross - net
  row: dict[str, Any] = {
    "quantity": str(sign * rng.choice([1, 2, 0.5])) if rng.random() < 0.95 else rng.choice(["0", "", "x", "3 st", 2, None]),
    "type": rng.choice(["PRODUCT"] * 12 + ["CUSTOM_AMOUNT", "GIFTCARD"]), "name": rng.choice(["Kaffe", "Kaffe", "Bulle", "", None]),
    "variantName": rng.choice(["Stor", "", None]), "vatPercentage": rate, "rowTaxableAmount": net + rng.choice([0] * 12 + [1, -1, 40]),
  }  # fmt: skip
  for key, chance in (("name", 0.05), ("type", 0.05), ("vatPercentage", 0.05), ("rowTaxableAmount", 0.04)):
    if rng.random() < chance:
      del row[key]
  return row, gross


def purchase(rng: random.Random) -> dict[str, Any]:
  refund = rng.random() < 0.3
  sign = -1 if refund else 1
  grouped: dict[str, Any] = {}
  products, gross = [], 0
  for _ in range(rng.choice([0, 1, 1, 2, 5])):
    row, amount = product(rng, sign, grouped)
    products.append(row)
    gross += amount
  row = {
    "purchaseUUID1": rng.choice([f"p-{rng.randint(1, 10**9)}"] * 30 + [""]), "currency": rng.choice(["SEK", "SEK", "sek", "NOK"]), "refund": refund,
    "products": products,
  }  # fmt: skip
  if rng.random() < 0.15:
    rate, amount = rng.choice(RATES), sign * rng.randint(1, 20_000)
    gross += amount
    tax = amount - rounded(amount / (1 + rate / 100))
    if rate:
      grouped[f"{rate:.1f}"] = grouped.get(f"{rate:.1f}", 0) + tax
    row["serviceCharge"] = {"amount": amount, **rng.choice([{"title": "Dricksavgift"}, {"title": None}, {}])}
    row["serviceCharge"] |= rng.choice([{"vatPercentage": rate}] * 4 + [{}])
    row["serviceCharge"] |= rng.choice([{}, {"quantity": "1"}, {"quantity": None}, {"quantity": "0"}, {"quantity": "x"}, {"quantity": "2.5"}])
  gross = gross or sign * rng.choice([0, 1, 12_500])
  row["amount"] = gross + rng.choice([0] * 15 + [1, -30, 300, -4000])
  vat = sum(grouped.values())
  if rng.random() < 0.8:
    row["vatAmount"] = vat
  if rng.random() < 0.05:
    grouped |= rng.choice([{"0.0": 100}, {"x": 5}, {"-6": 5}, {"25": 100}, {"12.0": None}, {"0.0": 0}])
  row |= rng.choice([{"groupedVatAmounts": grouped}] * 15 + [{"groupedVatAmounts": None}, {"groupedVatAmounts": {}}, {}])
  if rng.random() < 0.95:
    tenders = [rng.choice(TENDERS)] * rng.choice([1, 1, 1, 1, 2]) + ([rng.choice(TENDERS)] if rng.random() < 0.08 else []) if rng.random() < 0.96 else []
    tips = [{}] * 9 + [{"gratuityAmount": 0}, {"gratuityAmount": 500}]
    row["payments"] = [
      {**({"uuid": f"pay-{i}"} if rng.random() < 0.9 else {}), "type": t, "amount": gross, **rng.choice(tips)}
      for i, t in enumerate(tenders)
    ]
  day, clock = f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}", rng.choice(["21:59:59", "22:00:00", "22:59:59", "23:00:00", "10:00:00"])
  stamp = rng.choice(STAMPS[:2] * 8 + STAMPS).format(d=day, t=clock)
  row |= rng.choice([{"created": stamp}] * 6 + [{"timestamp": stamp}, {"created": "", "timestamp": stamp}, {}])
  row |= rng.choice([{"globalPurchaseNumber": 42, "purchaseNumber": 7}, {"purchaseNumber": 7}, {"globalPurchaseNumber": None, "purchaseNumber": 8}, {}])
  row |= rng.choice([{"country": "SE"}, {"country": "SE"}, {"country": None}, {}])
  row |= rng.choice([{}, {}, {"refunded": True}, {"refunded": False}])
  if refund:
    row |= rng.choice([{"refundsPurchaseUUID1": "p-1"}] * 5 + [{"refundsPurchaseUUID1": None}, {}])
  return row


def main() -> None:
  rng = random.Random(20261229)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": [purchase(rng)]} for _ in range(4000)]}))
    command = ["node", str(HERE / "run.mjs"), "parity:webshops_zettle_oracle.ts", "rows", str(inputs), "--out", str(OUT), "--conditions", "react-server"]
    subprocess.run(command, check=True)


if __name__ == "__main__":
  main()
