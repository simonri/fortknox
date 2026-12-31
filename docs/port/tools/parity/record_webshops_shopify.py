"""Record the Shopify order mapping fixture from Accounted (PLAN §6.2), on seeded orders.

docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_shopify.py   # writes webshops/shopifyRows"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops/shopifyRows.expected.json.gz"
RATES = [25, 25, 25, 12, 6, 7, 19, 8, 16, 20, 25.5, 5.5]
COUNTRIES = ["SE", "de", " no ", "ZZ", "Germany", "", None]
JUNK = ["nope", "", "12,50", "1e3", "-15.005", "0", "0.00"]


def money(value: float | str) -> dict[str, Any]:
  return {"shopMoney": {"amount": value if isinstance(value, str) else f"{value:.2f}", "currencyCode": "sek"}}


def tax_line(rng: random.Random, rate: float, tax: float) -> dict[str, Any]:
  return {"ratePercentage": rng.choice([rate] * 25 + [None, 0]), "priceSet": money(tax)}


def part(rng: random.Random, included: bool) -> tuple[float, list[tuple[float, float]]]:
  """(the part's price as the store shows it, its [(rate, tax)])"""
  net = rng.randint(1, rng.choice([300, 50_000, 900_000])) / 100
  taxes = [(rate, round(net * rate / 100, 2)) for rate in rng.choice([[], [rng.choice(RATES)], [rng.choice(RATES)], [rng.choice(RATES)], [25, 12]])]
  return round(net + sum(tax for _, tax in taxes), 2) if included else net, taxes


def order(rng: random.Random) -> dict[str, Any]:
  included = rng.random() < 0.6
  lines, shipping, totals, total = [], [], {}, 0.0
  for i in range(rng.choice([1, 1, 2, 3, 6])):
    price, taxes = part(rng, included)
    total += price + (0 if included else sum(tax for _, tax in taxes))
    for rate, tax in taxes:
      totals[rate] = totals.get(rate, 0) + tax
    line: dict[str, Any] = {"name": f"Vara {i}", "quantity": rng.randint(1, 9), "discountedTotalSet": money(price), "taxLines": [tax_line(rng, r, t) for r, t in taxes]}
    if rng.random() < 0.9:
      line["requiresShipping"] = rng.random() < 0.5
    lines.append(line)
  if rng.random() < 0.5:
    price, taxes = part(rng, included)
    total += price + (0 if included else sum(tax for _, tax in taxes))
    for rate, tax in taxes:
      totals[rate] = totals.get(rate, 0) + tax
    shipping.append({"title": rng.choice([None, "", "PostNord"]), "discountedPriceSet": money(price), "taxLines": [tax_line(rng, r, t) for r, t in taxes]})
  if rng.random() < 0.1:
    shipping.append({"title": "Gratis", "discountedPriceSet": money(0.0), "taxLines": []})
  total = round(total + rng.choice([0] * 12 + [0.01, -0.01, 0.4, -0.5, 0.51, -100, 250]), 2)
  day, clock = f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}", rng.choice(["21:59:59", "22:00:00", "22:59:59", "23:00:00", "10:00:00"])
  row: dict[str, Any] = {
    "legacyResourceId": str(rng.randint(1, 10**12)), "name": f"#{rng.randint(1, 9999)}", "test": rng.random() < 0.02,
    "createdAt": f"{day}T{clock}Z", "processedAt": f"{day}T{clock}Z" if rng.random() < 0.98 else "igar", "updatedAt": f"{day}T{clock}Z",
    "displayFinancialStatus": rng.choice(["PAID"] * 8 + ["PARTIALLY_REFUNDED", "REFUNDED", "PENDING", None]),
    "cancelledAt": rng.choice([None] * 9 + [f"{day}T{clock}Z"]), "paymentGatewayNames": rng.choice([[], ["Klarna"], ["Shopify Payments", "gift_card"], [""]]),
    "taxesIncluded": included, "totalPriceSet": money(rng.choice([total] * 30 + JUNK)),
    "taxLines": [tax_line(rng, rate, tax) for rate, tax in totals.items()],
    "lineItems": {"pageInfo": {"hasNextPage": rng.random() < 0.03}, "nodes": lines if rng.random() < 0.98 else []},
    "shippingLines": {"pageInfo": {"hasNextPage": rng.random() < 0.02}, "nodes": shipping},
    "refunds": [
      {"legacyResourceId": str(rng.randint(1, 10**12)), "createdAt": f"{day}T{clock}Z", "totalRefundedSet": money(rng.choice([rng.randint(1, max(2, int(abs(total) * 100))) / 100] * 20 + JUNK))}
      for _ in range(rng.choice([0, 0, 1, 1, 2, 3]))
    ],
  }  # fmt: skip
  for field in ("shippingAddress", "billingAddress"):
    if rng.random() < 0.9:
      row[field] = rng.choice([None, *({"countryCodeV2": country} for country in COUNTRIES)])
  return row


def main() -> None:
  rng = random.Random(20261229)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": [order(rng)]} for _ in range(3000)]}))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:webshops_shopify_oracle.ts", "shopifyRows", str(inputs), "--out", str(OUT)], check=True)


if __name__ == "__main__":
  main()
