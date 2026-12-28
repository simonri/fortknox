"""Re-record the collections payment record's parity fixtures from Accounted's src/lib/collections/payment-record.tsx (PLAN 4.6, 6.2).

  docs/port/tools/parity/setup.sh                                                        # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_invoicing_collections_payment_record.py)

pypdfium2 comes from the API's environment, hence `uv run`.

- `collections_payment_record`: the file name and the rows, over missing names, odd references, öre and both clocks.
- `collections_payment_record_pdf_text`: PaymentRecordPDF's react-pdf output reduced to its words as pypdfium2 extracts them.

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
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
ORACLE = "parity:invoicing_collections_payment_record_oracle.ts"

PAYMENT = {"provider_payment_ref": "pay/1", "paid_at": "2026-09-27", "total": 1100.5, "capital_paid": 1000.25, "to_creditor_other": 0, "to_agency": 100.25}
BASE: dict[str, Any] = {
  "providerName": "Acme Inkasso",
  "company": {"company_name": "Testbolaget AB", "org_number": "5560125790"},
  "invoice": {"invoice_number": "1042", "customer_name": "Kund AB"},
  "caseNumber": "CASE-77",
  "payment": PAYMENT,
  "currency": "SEK",
  "clearingAccount": "1689",
  "bookedAt": "2026-10-06T12:00:00.000Z",
  "bookedBy": "Anna Andersson",
  "automatic": False,
  "replaces": None,
}
RENDERED = [
  BASE,
  {
    **BASE,
    "payment": {**PAYMENT, "total": 1234567.89, "capital_paid": 1234000, "to_creditor_other": 67.89, "to_agency": 500},
    "bookedAt": "2026-12-01T08:05:00.000Z",
    "automatic": True,
    "replaces": "C12, stornerad genom C13",
  },
  {**BASE, "providerName": None, "company": None, "invoice": {"invoice_number": None, "customer_name": None}, "caseNumber": None},
]
CASES = [
  *RENDERED,
  {**BASE, "providerName": "  ", "company": {"company_name": None, "org_number": "  "}, "replaces": "  "},
  {**BASE, "invoice": {"invoice_number": "F/2026 å-1", "customer_name": ""}, "payment": {**PAYMENT, "provider_payment_ref": "/å/", "total": None}},
  {**BASE, "invoice": {"invoice_number": "x" * 60, "customer_name": "Å"}, "payment": {**PAYMENT, "provider_payment_ref": "r_" * 40, "to_agency": 0}},
  {**BASE, "bookedAt": "2026-03-29T01:00:00.000Z", "company": {"company_name": "A", "org_number": "195001182046"}},
]


def run(export: str, cases: list[dict[str, Any]], out: Path) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": [case]} for case in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(out)], check=True)
  Path(f.name).unlink()


def record_pdf_text() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    run("renderPdf", RENDERED, raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    pdf = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = " ".join(page.get_textpage().get_text_range() for page in pdf).split()
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  path = OUT / "collections_payment_record_pdf_text.expected.json.gz"
  with path.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


if __name__ == "__main__":
  run("record", CASES, OUT / "collections_payment_record.expected.json.gz")
  record_pdf_text()
