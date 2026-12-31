"""Record the OSS underlag fixture from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_oss_underlag.py   # writes webshops/ossUnderlag"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"
QUARTERS = [(2026, 3), (2026, 1), (2025, 4), (2024, 1)]
RATES = [19, 7, 20, 25.5, 5.5, 25, 12, 0]
VOUCHER_SERIES = ["A", "A", "B", "a", None]
SALES = [
  {"account_number": "3106", "account_name": "Försäljning varor till annat EU-land, momspliktig", "country": None, "vat_rate": None},
  {"account_number": "3149", "account_name": "Försäljning OSS Tyskland 19 %", "country": "DE", "vat_rate": 19},
  {"account_number": "3150", "account_name": "Försäljning enl. OSS (Frankrike 20%)", "country": "FR", "vat_rate": 20},
  {"account_number": "3151", "account_name": "Försäljning OSS Tyskland 7%", "country": "DE", "vat_rate": 7},
  {"account_number": "3152", "account_name": "Försäljning OSS (FI) 25,5 procent", "country": "FI", "vat_rate": 25.5},
]
VAT = [
  {"account_number": "2611", "account_name": "Utgående moms på försäljning inom Sverige, 25 %", "country": None, "vat_rate": None},
  {"account_number": "2670", "account_name": "Utgående moms på försäljning inom EU, OSS", "country": None, "vat_rate": None},
  {"account_number": "2671", "account_name": "Utgående moms OSS Tyskland", "country": "DE", "vat_rate": None},
  {"account_number": "2672", "account_name": "VAT France", "country": None, "vat_rate": None},
  {"account_number": "2673", "account_name": "Privat Spanien", "country": None, "vat_rate": None},
  {"account_number": "2674", "account_name": "Moms OSS alla länder", "country": "EU", "vat_rate": None},
]


def month(quarter: tuple[int, int], offset: int = 0) -> str:
  index = quarter[0] * 12 + (quarter[1] - 1) * 3 + offset
  return f"{index // 12}-{index % 12 + 1:02d}"


def scene(rng: random.Random) -> dict[str, Any]:
  """A quarter's verifikat, with stornos, rättelser and orders of every kind, on a chart some of whose accounts name a country."""
  quarter = rng.choice(QUARTERS)
  chart_sales = [a if rng.random() < 0.8 else {**a, rng.choice(["country", "vat_rate"]): None} for a in SALES]
  chart_vat = [a if rng.random() < 0.9 else {**a, "country": "FR"} for a in VAT if a["account_number"] != "2611" or rng.random() < 0.5]
  countries = [[a["account_number"], {"country": a["country"], "vat_rate": a["vat_rate"]}] for a in chart_sales if a["country"] and a["vat_rate"]]
  countries += [[a["account_number"], {"country": a["country"], "vat_rate": None}] for a in chart_vat if a["country"]]
  vat_accounts = sorted({"2670", *(a["account_number"] for a in chart_vat if a["country"])})

  def day(offset: int = 0) -> str:
    return f"{month(quarter, offset)}-{rng.randint(1, 28):02d}"

  def amount() -> float:
    return rng.choice([1000, 0.01, 0.02, round(rng.uniform(1, 5000), 2), round(rng.uniform(1, 5000), 2), round(rng.uniform(1, 100), 2)])

  def line(account: str, value: float) -> dict[str, Any]:
    debit, credit = (0, value) if value >= 0 else (-value, 0)
    # numeric columns arrive as numbers or, from some drivers, as text.
    return {"account_number": account, "debit_amount": rng.choice([debit, str(debit), None if debit == 0 else debit]), "credit_amount": credit}

  entries: list[dict[str, Any]] = []
  linked_dates: list[list[Any]] = []

  def entry(lines: list[dict[str, Any]], **links: Any) -> str:
    id_ = f"e{len(entries) + 1}"
    row = {"id": id_, "voucher_series": rng.choice(VOUCHER_SERIES), "voucher_number": rng.randint(1, 40), "entry_date": day(rng.randint(0, 2))}
    entries.append(row | {"description": f"Verifikat {id_}", "status": "posted", "reverses_id": None, "correction_of_id": None, "lines": lines} | links)
    return id_

  for _ in range(rng.choice([0, 1, 2, 4, 7])):
    sign = rng.choice([1, 1, 1, -1])
    lines = []
    for account in rng.sample(chart_sales, rng.choice([0, 1, 1, 1, 2, 3])):
      net = amount()
      lines.append(line(account["account_number"], sign * net))
      if rng.random() < 0.8:
        rate = account["vat_rate"] or rng.choice(RATES)
        lines.append(line(rng.choice(["2670", *vat_accounts, "2671"]), sign * round(net * rate / 100 * rng.choice([1, 1, 1, 1.1]), 2)))
    if not lines or rng.random() < 0.1:
      lines.append(line(rng.choice(vat_accounts), sign * amount()))
    id_ = entry(lines)
    flipped = [{**row, "debit_amount": row["credit_amount"], "credit_amount": row["debit_amount"]} for row in lines]
    roll = rng.random()
    if roll < 0.2:
      entry(flipped, reverses_id=id_)
      if rng.random() < 0.6:
        entry(lines, correction_of_id=id_)
    elif roll < 0.45:
      gone = f"gone{len(entries)}"
      entries[-1][rng.choice(["reverses_id", "correction_of_id"])] = gone
      if rng.random() < 0.8:
        linked_dates.append([gone, day(rng.choice([-7, -3, -1, 0, 3]))])

  ids = [e["id"] for e in entries]
  orders: list[dict[str, Any]] = []
  parents: list[list[Any]] = []

  def order(entry_id: str | None) -> dict[str, Any]:
    id_ = f"o{len(orders) + 1}"
    refund = rng.random() < 0.35
    parent = rng.choice([None, f"o{rng.randint(1, 9)}", f"p{len(orders)}"]) if refund else None
    if parent and parent.startswith("p"):
      parents.append([parent, rng.choice([None, day(-3), day(-8), day(0)])])
    buckets = []
    for rate in rng.sample(RATES, rng.choice([0, 1, 1, 2])):
      net = amount() * rng.choice([1, -1])
      buckets.append({"rate": rate, "net": net, "tax": round(net * rate / 100, 2)})
    currency = rng.choice(["SEK", "SEK", "eur", "DKK"])
    return {
      "id": id_, "platform": "shopify", "row_type": "refund" if refund else "order", "parent_order_id": parent, "order_number": rng.choice(["#", "#Ö", ""]) + id_,
      "customer_country": rng.choice(["DE", "DE", "FR", " fr ", "SE", None, "NO", "fi"]), "currency": currency,
      "exchange_rate": 1 if currency == "SEK" else rng.choice([None, 0, 11.2534, 1.5133, 10.9455]), "vat_breakdown": buckets,
      "journal_entry_id": entry_id if rng.random() < 0.8 else None, "manually_booked_journal_entry_id": entry_id if rng.random() < 0.3 else None,
      "manually_booked_at": rng.choice([None, None, None, "2026-08-16T10:00:00Z"]), "invoice_id": rng.choice([None, None, None, "i1"]),
      "legacy_transaction_id": rng.choice([None, None, None, "t1"]), "is_paid": rng.random() < 0.8, "paid_date": day(), "order_date": day(),
    }  # fmt: skip

  for _ in range(rng.choice([0, 0, 1, 3, 6])):
    orders.append(order(rng.choice(ids) if ids else None))
  quarter_orders = rng.sample(orders, rng.randint(0, len(orders)))
  for _ in range(rng.choice([0, 0, 2])):
    orders.append(order(rng.choice([None, "elsewhere"])))
    quarter_orders.append(orders.pop())

  rates: list[list[Any]] = []
  for currency in ("SEK", "EUR", "DKK"):
    for offset in (2, -1, -4, -7):
      end = f"{month(quarter, offset)}-{ {0: 31, 1: 31, 2: 30, 3: 30}[(quarter[1] - 1 + (offset - 2) // 3) % 4] }"  # fmt: skip
      rate = 1 if currency == "EUR" else rng.choice([11.331, 10.9, 7.46, 11.0005])
      lookup = rng.choice([{"ok": True, "rate": {"currency": currency, "rate": rate, "date": end}}] * 12 + [{"ok": True, "rate": None}, {"ok": False}])
      rates.append([f"{currency}|{end}", lookup])

  return {
    "quarter": {"year": quarter[0], "quarter": quarter[1]},
    "revenueAccounts": [a["account_number"] for a in chart_sales],
    "vatAccounts": vat_accounts,
    "entries": entries,
    "orders": orders,
    "parentBookingDates": parents,
    "accountCountries": countries,
    "linkedEntryDates": linked_dates,
    "quarterOrders": quarter_orders,
    "releasedEntryIds": rng.sample(ids, rng.randint(0, len(ids))),
    "chart": {"salesAccounts": chart_sales, "vatAccounts": chart_vat},
    "rates": rates,
  }


def main() -> None:
  rng = random.Random(20261231)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": [scene(rng)]} for _ in range(1500)]}))
    out = OUT / "ossUnderlag.expected.json.gz"
    oracle = "parity:webshops_oss_underlag_oracle.ts"
    subprocess.run(["node", str(HERE / "run.mjs"), oracle, "ossUnderlag", str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


if __name__ == "__main__":
  main()
