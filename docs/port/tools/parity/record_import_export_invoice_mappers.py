"""Record the provider invoice mappers' parity fixtures from Accounted (PLAN 6.2; import_export.api.02).

  docs/port/tools/parity/setup.sh                                            # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_invoice_mappers.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (import_export_invoice_mappers_oracle.ts) | Python                                       |
| ------------------------------ | -------------------------------------------- | -------------------------------------------- |
| map_sales_invoice              | entity-mapper.ts#mapSalesInvoice             | entity_mapper.map_sales_invoice              |
| map_supplier_invoice           | entity-mapper.ts#mapSupplierInvoice          | entity_mapper.map_supplier_invoice           |
| plan_invoice_line_completion   | complete-invoice-lines.ts                    | complete_invoice_lines                       |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT = ROOT / "services/api/src/api/tests/parity/import_export"
RATES = {f"{currency}|2026-03-14": {"currency": currency, "rate": rate, "date": "2026-03-13"} for currency, rate in (("EUR", 11.2345), ("USD", 10.4555))}
STATUSES = ["draft", "sent", "booked", "paid", "overdue", "cancelled", "credited", "unknown"]


def run(export: str, cases: list[list[object]], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  module = "parity:import_export_invoice_mappers_oracle.ts"
  out = OUT / f"{name}.expected.json.gz"
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(out)], check=True, env=dict(os.environ))


def maybe(rng: random.Random, share: float, key: str, value: object) -> dict[str, object]:
  return {key: value} if rng.random() < share else {}


def dto(rng: random.Random, supplier: bool) -> dict[str, object]:
  """A provider invoice: mostly consistent (net + VAT = total), each figure sometimes unstated, wrong or negative."""
  currency = rng.choices(["SEK", "EUR", "USD", "THB", "", "eur"], [10, 3, 2, 1, 1, 1])[0]
  credit = rng.random() < 0.3
  sign = -1 if credit and rng.random() < 0.6 else 1

  def money(value: float) -> dict[str, object]:
    return {"value": value, "currencyCode": currency}

  rates = rng.choice([[25], [25], [12], [6], [0], [25, 6], [25, 12, 0], [19], [0.25], [24.9]])
  state_rate, state_vat, unit = rng.random() < 0.7, rng.random() < 0.4, rng.random() < 0.7
  lines: list[dict[str, object]] = []
  net = vat = 0.0
  for position in range(rng.choice([0, 1, 1, 2, 3, 4])):
    if rng.random() < 0.1:
      kind = maybe(rng, 0.5, "lineType", rng.choice(["text", "product"]))
      lines.append({"id": str(position), "itemName": "Text", "lineExtensionAmount": money(0), "taxPercent": 0, "quantity": 0, **kind})
      continue
    percent = rng.choice(rates)
    amount = rng.choice([round(rng.uniform(1, 5000), 2), rng.randrange(1, 9000), round(rng.uniform(1, 100), 3)])
    if rng.random() < 0.15:
      amount = -amount
    line_vat = round(amount * (percent / 100 if percent > 1 else percent), 2)
    net, vat = net + amount, vat + line_vat
    line: dict[str, object] = {"id": str(position), "lineExtensionAmount": money(amount * sign)}
    line |= maybe(rng, 0.8, "description", "Konsulttid") | maybe(rng, 0.8, "quantity", rng.choice([0, 1, 2.5, 10]) * sign)
    line |= {"taxPercent": percent} if state_rate else {}
    line |= {"taxAmount": money(line_vat * sign)} if state_vat else {}
    line |= {"unitPrice": money(round(amount, 2))} if unit else {}
    line |= maybe(rng, 0.6, "unitCode", rng.choice(["h", "", "st"]))
    if supplier:
      line |= maybe(rng, 0.95, "accountNumber", rng.choice(["4000", "5410", "6110"]))
    lines.append(line)
  net, vat = round(net, 2), round(vat, 2)
  total = round(net + vat, rng.choice([2, 2, 2, 0]))
  if supplier and rng.random() < 0.4:
    lines.append({"id": "vat", "accountNumber": "2641", "lineExtensionAmount": money(vat * sign)})
    lines.append({"id": "payable", "accountNumber": "2440", "lineExtensionAmount": money(-total * sign)})
  if rng.random() < 0.1:
    total = rng.choice([0, round(total + 500, 2), -total])
  stated = {"payableAmount": money(total * sign)} | maybe(rng, 0.6, "lineExtensionAmount", money(net * sign))
  balance = rng.choice([0, total, total, round(total / 3, 2), 0.004, -1])
  payment = {"paid": rng.random() < 0.3, "balance": money(balance)} | maybe(rng, 0.5, "lastPaymentDate", "2026-04-01")
  payment |= maybe(rng, 0.5, "source", rng.choice(["enum", "balance"]))
  result: dict[str, object] = {
    "id": "1",
    "invoiceNumber": rng.choice(["1001", "1001", "", " "]),
    "issueDate": rng.choice(["2026-03-14", "2026-03-14", "2026-03-14T00:00:00", "2026-05-01", ""]),
    "currencyCode": currency,
    "status": rng.choice(STATUSES),
    "lines": lines,
    "legalMonetaryTotal": stated,
    "paymentStatus": payment,
  }
  result |= maybe(rng, 0.6, "taxTotal", {"taxAmount": money(vat * sign)}) | maybe(rng, 0.5, "dueDate", "2026-04-14")
  result |= maybe(rng, 0.3, "note", rng.choice(["Tack!", "  ", ""])) | maybe(rng, 0.1, "totalUnresolved", True)
  if credit:
    result |= {"invoiceTypeCode": "381"} | maybe(rng, 0.6, "creditedInvoiceRef", rng.choice([{"invoiceNumber": " 900 "}, {"id": "9"}]))
  if supplier:
    evidence = {"itemsComplete": rng.random() < 0.5, "vatSource": "voucher"}
    result |= maybe(rng, 0.3, "ocrNumber", "123") | maybe(rng, 0.2, "supplierEvidence", evidence) | maybe(rng, 0.3, "deliveryDate", "2026-03-10")
  return result


def row(rng: random.Random, invoice: dict) -> dict[str, object]:
  total = invoice["legalMonetaryTotal"]["payableAmount"]["value"]
  if invoice.get("invoiceTypeCode"):
    total = -abs(total)
  if rng.random() < 0.1:
    total += rng.choice([0.004, 0.01, 100])
  return {
    "id": "invoice",
    "user_id": "user",
    "customer_id": "customer",
    "invoice_number": "1001",
    "invoice_date": "2026-03-14",
    "total": total,
    "subtotal": rng.choice([total, total, None, round(total * 0.8, 2)]),
    "vat_amount": rng.choice([0, 0, None, round(total * 0.2, 2)]),
    "vat_rate": rng.choice([25, None, 0, 6]),
    "vat_treatment": "standard_25",
    "currency": rng.choice([invoice["currencyCode"], None]),
    "exchange_rate": rng.choice([None, 11.2345]),
    "invoice_items": [],
  }


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(20260314)
  planned = [dto(rng, supplier=False) for _ in range(1200)]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    run("sales", [[dto(rng, supplier=False), RATES] for _ in range(1500)], "map_sales_invoice", tmp)
    run("supplier", [[dto(rng, supplier=True), RATES] for _ in range(1500)], "map_supplier_invoice", tmp)
    run("plan", [[row(rng, invoice), invoice] for invoice in planned], "plan_invoice_line_completion", tmp)


if __name__ == "__main__":
  main()
