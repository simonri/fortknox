"""Record the webshop booking fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_booking.py   # writes webshops/booked and webshops/ruleProblems"""

import json
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"
COUNTRIES = ["SE", "se", "DK", "DE", "FI", "NO", "US", "GB", None, "", "  "]
RATES = [25, 25, 25, 12, 6, 0, 19, 7, 25.5]
REVENUE = ["3001", "3011", "3012", "3105", "3106", "3108", "3305", "3740", "3990", "1930"]
VAT = ["2611", "2650", "2670", "2690", "2890", "1930", None]
TREATMENTS = [None, None, "oss", "standard_25", "standard_12", "exempt", "export_goods", "reverse_charge_eu_goods"]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = OUT / f"{export}.expected.json.gz"
  subprocess.run(["node", str(HERE / "run.mjs"), "parity:webshops_booking_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


def rule(rng: random.Random) -> dict[str, Any]:
  country = rng.choice(["EU", "NON_EU", "SE", "DE", "DK", "FI", "NO", "US", "XX"])
  base = {"country": country, "vat_rate": rng.choice([None, None, *RATES])}
  if rng.random() < 0.35:
    return {**base, "mode": "swedish", **rng.choice([{}, {"revenue_account": None}, {"revenue_account": rng.choice(REVENUE)}])}
  return {**base, "mode": "accounts", "revenue_account": rng.choice(REVENUE), "vat_account": rng.choice(VAT)}


def order(rng: random.Random) -> list[Any]:
  buckets = []
  for _ in range(rng.choice([0, 1, 1, 1, 2, 3])):
    rate = rng.choice(RATES)
    net = rng.choice([1, 1, 1, 1, -1, 0]) * rng.randint(1, 500000) / 100
    buckets.append({"rate": rate, "net": net, "tax": round(net * rate / 100, rng.choice([2, 2, 3]))})
  tax = round(sum(b["tax"] for b in buckets), 2) if buckets else rng.choice([0, rng.randint(0, 9000) / 100])
  gap = rng.choice([0, 0, 0, 0.01, -0.02, 0.4, 1, 1.01, -1.01, rng.randint(-20000, 20000) / 100])
  gross = round((sum(b["net"] for b in buckets) if buckets else rng.randint(0, 90000) / 100) + tax + gap, 2)
  refund = rng.random() < 0.3
  currency = rng.choice(["SEK", "SEK", "sek", "EUR", "usd"])
  rate_sek = 1 if currency.upper() == "SEK" else rng.choice([None, 11.2345, 10.9455, 0.987])
  total = -abs(gross) if refund else gross
  total_sek = None if rate_sek is None else round(total * rate_sek, 2)
  method = rng.choice([None, "swish", "bacs", "shopify_payments"])
  row = {
    "platform": rng.choice(["shopify", "shopify", "shopify", "woocommerce", None]), "customer_country": rng.choice(COUNTRIES),
    "ships_nothing": rng.choice([True, False, None]), "row_type": "refund" if refund else "order", "order_number": "#1042", "payment_method": method,
    "payment_method_title": rng.choice([None, "", "Swish"]), "currency": currency, "total": total, "total_tax": -tax if refund else tax,
    "total_sek": total_sek, "exchange_rate": rate_sek, "vat_breakdown": buckets,
  }  # fmt: skip
  account_map = {"swish": {"mode": "book", "account": "1930"}, "bacs": {"mode": "invoice"}}
  settings = rng.choice([None, *[{"payment_method_account_map": account_map, "country_account_rules": [rule(rng) for _ in range(rng.randint(0, 5))]}] * 5])
  template = rng.choice([None, {"25": "3041"}, {"25": "3041", "12": "3042", "6": "3043", "0": "3100"}])
  return [row, settings, rng.choice([None, None, "1580"]), template]


def rules_and_chart(rng: random.Random) -> list[Any]:
  names = ["Försäljning", "Försäljning 25 % moms", "Försäljning 12 % moms", "Försäljning export 25 % moms"]
  chart = [
    {
      "account_number": number, "account_name": rng.choice(names), "account_class": int(number[0]), "is_active": rng.random() < 0.93,
      "default_vat_rate": rng.choice([None, None, None, 0.25, 0.12, 0]), "default_vat_treatment": rng.choice(TREATMENTS),
      "vat_box": rng.choice([None, None, None, "10", "30"]) if number[0] == "2" else None,
    }
    for number in [*REVENUE, *[vat for vat in VAT if vat and vat != "1930"]] if rng.random() < 0.93
  ]  # fmt: skip
  return [[rule(rng) for _ in range(rng.randint(1, 5))], chart]


if __name__ == "__main__":
  rng = random.Random(1032)
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as directory:
    record(Path(directory), "booked", [order(rng) for _ in range(4000)])
    record(Path(directory), "ruleProblems", [rules_and_chart(rng) for _ in range(3000)])
