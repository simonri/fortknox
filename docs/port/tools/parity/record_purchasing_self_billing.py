"""Re-record the self-billing parity fixtures from Accounted's src/lib/supplier-invoices/self-billing (PLAN 4.6, 6.2).

  docs/port/tools/parity/setup.sh                                                        # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_purchasing_self_billing.py)

pypdfium2 comes from the API's environment, hence `uv run`.

- `self_billing_vat_summary`, `self_billing_pdf_filename`: the exports over rates in both units, öre that does not sum in
  binary, and seller names with characters a file name drops.
- `self_billing_pdf_text`: renderSelfBillingPdfBuffer's react-pdf output reduced to its words as pypdfium2 extracts them:
  an invoice, its credit note, and one of several pages with a foreign buyer, every payee line and a delivery date.

The cases are fixed, so a re-record reproduces the files byte for byte.
"""

import base64
import gzip
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
ORACLE = "parity:purchasing_self_billing_oracle.ts"

NO_PAYEE = {"bankgiro": None, "plusgiro": None, "iban": None, "bic": None, "clearing_number": None, "account_number": None}
SNAPSHOT: dict[str, Any] = {
  "v": 1,
  "seller": {
    "name": "Exempel Energi AB",
    "org_number": "5599887766",
    "vat_number": "SE559988776601",
    "address_line1": "Bruksvägen 2",
    "address_line2": None,
    "postal_code": "662 30",
    "city": "Åmål",
    "country": "SE",
  },
  "buyer": {
    "name": "Exempelbolaget AB",
    "org_number": "5566778899",
    "vat_number": None,
    "address_line1": "Storgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
  },
  "pay_to": {**NO_PAYEE, "bankgiro": "5050-1055"},
  "agreement_ref": "Flexavtal 2026",
  "acceptance_text": "Godkänd enligt avtalet.",
  "credits": None,
}
INVOICE: dict[str, Any] = {
  "supplier_invoice_number": "SF-007",
  "invoice_date": "2026-09-30",
  "due_date": "2026-10-30",
  "delivery_date": None,
  "currency": "SEK",
  "subtotal": 15456.89,
  "vat_amount": 3864.11,
  "total": 19321,
  "is_credit_note": False,
}


def item(sort_order: int, description: str, quantity: float, unit: str | None, price: float, total: float, rate: float, vat: float) -> dict[str, Any]:
  return {
    "sort_order": sort_order,
    "description": description,
    "quantity": quantity,
    "unit": unit,
    "unit_price": price,
    "line_total": total,
    "vat_rate": rate,
    "vat_amount": vat,
  }


ITEMS = [
  item(1, "Handelsavgift", 1, "st", -2107.7, -2107.7, 0.25, -526.92),
  item(0, "Flexintäkt augusti", 1, "st", 17564.15, 17564.15, 0.25, 4391.03),
  item(2, "Öresavrundning", 1, "st", 0.44, 0.44, 0, 0),
]
MANY = [item(n, f"Leverans {n + 1}", 1234.56789, None, 10.05, 12407.41, rate, 744.44) for n, rate in enumerate([0.06, 12, 0.25] * 20)]


def render_cases() -> list[dict[str, Any]]:
  credit = {**SNAPSHOT, "credits": {"number": "SF-007", "invoice_date": "2026-09-30"}}
  full = {
    **SNAPSHOT,
    "buyer": {**SNAPSHOT["buyer"], "address_line2": "c/o Ek", "country": "FI", "vat_number": "FI12345678"},
    "pay_to": {
      "bankgiro": "5050-1055",
      "plusgiro": "12345-6",
      "iban": "SE4550000000058398257466",
      "bic": "ESSESESS",
      "clearing_number": "8327",
      "account_number": "123456789",
    },
  }
  return [
    {"args": [{"invoice": INVOICE, "items": ITEMS, "snapshot": SNAPSHOT}]},
    {"args": [{"invoice": {**INVOICE, "supplier_invoice_number": "SF-008", "is_credit_note": True}, "items": ITEMS, "snapshot": credit}]},
    {"args": [{"invoice": {**INVOICE, "delivery_date": "2026-09-28", "total": 744444.6}, "items": MANY, "snapshot": full}]},
  ]


def run(export: str, cases: list[dict[str, Any]], out: Path) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(out)], check=True)
  Path(f.name).unlink()


def record_pdf_text() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    run("renderPdf", render_cases(), raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    pdf = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = " ".join(page.get_textpage().get_text_range() for page in pdf).split()
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  path = OUT / "self_billing_pdf_text.expected.json.gz"
  with path.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


def main() -> None:
  halves = [item(n, "x", 1, "st", 1.005, 1.005, rate, 0.125) for n, rate in enumerate([0.25, 25, 0.12, 12, 0.06, 6, 0, 0.25])]
  run("vatSummary", [{"args": [rows]} for rows in (ITEMS, MANY, halves, [])], OUT / "self_billing_vat_summary.expected.json.gz")
  names = ["Exempel Energi AB", 'A/B "X"', "  Å & Ö - 3.0  ", "x" * 70, "a" * 59 + " b", "/", "", None, "Ⅷ ½ Ab\u0301c", "東京 株式会社", "a\u00a0b\tc"]
  cases = [{"args": [{"number": number, "isCreditNote": credit, "sellerName": name}]} for name in names for number, credit in (("SF-1", False), (None, True))]
  run("pdfFilename", cases, OUT / "self_billing_pdf_filename.expected.json.gz")
  record_pdf_text()


if __name__ == "__main__":
  main()
