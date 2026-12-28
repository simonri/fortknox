"""Re-record the kvittning parity fixtures from Accounted's src/lib/invoices/counterparty-setoff (PLAN 4.6, 6.2).

  docs/port/tools/parity/setup.sh                                                        # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_invoicing_setoff_note.py)

pypdfium2 comes from the API's environment, hence `uv run`.

- `setoff_id`: the name based id over a pair and its ordinal.
- `setoff_note_filename`: the file name over missing, odd and long invoice numbers.
- `setoff_note_pdf_text`: SetoffNotePDF's react-pdf output reduced to its words as pypdfium2 extracts them.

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
ORACLE = "parity:invoicing_setoff_note_oracle.ts"

INVOICE = {"number": "2631", "invoiceDate": "2026-08-31", "total": 1388, "remainingBefore": 1388, "remainingAfter": 0, "applied": 1388}
SUPPLIER = {"number": "SF-07", "arrivalNumber": 41, "invoiceDate": "2026-09-11", "total": 4504, "remainingBefore": 4504, "remainingAfter": 3116}
BASE: dict[str, Any] = {
  "companyName": "Testbolaget AB",
  "companyOrgNumber": "556012-5790",
  "counterpartyName": "Exempel Energi AB",
  "counterpartyOrgNumber": "5599887766",
  "setoffDate": "2026-09-30",
  "voucherLabel": "A42",
  "amount": 1388,
  "oreRounding": 0,
  "invoice": INVOICE,
  "supplierInvoice": SUPPLIER,
  "net": {"direction": "we_pay", "amount": 3116},
  "receivableAccount": "1510",
  "payableAccount": "2440",
  "note": "Flexavtal",
  "generatedAt": "2026-10-21",
}
RENDERED = [
  BASE,
  # Rounded down: Dr 3740; the invoice has no applied amount of its own.
  {
    **BASE,
    "amount": 3136,
    "oreRounding": 0.18,
    "invoice": {k: v for k, v in INVOICE.items() if k != "applied"} | {"total": 3136.18, "remainingBefore": 3136.18},
    "net": {"direction": "they_pay", "amount": 1234567.89},
  },
  # Rounded up: Cr 3740, and a supplier invoice named by its löpnummer.
  {
    **BASE,
    "amount": 3136,
    "oreRounding": -0.18,
    "invoice": {**INVOICE, "total": 3135.82, "remainingBefore": 3135.82, "applied": 3135.82},
    "supplierInvoice": {**SUPPLIER, "number": None},
    "net": {"direction": "settled", "amount": 0},
  },
  # The issue verifikat booked the öre: 1510 gives up 1 000,00 and nothing lands on 3740.
  {**BASE, "amount": 1000, "invoice": {**INVOICE, "total": 999.75, "remainingBefore": 999.75, "applied": 999.75}},
  # Nothing known but the pair.
  {
    **BASE,
    "companyName": None,
    "companyOrgNumber": None,
    "counterpartyName": None,
    "counterpartyOrgNumber": None,
    "voucherLabel": None,
    "invoice": {**INVOICE, "number": None},
    "supplierInvoice": {**SUPPLIER, "number": None, "arrivalNumber": None},
    "receivableAccount": None,
    "note": None,
  },
  {**BASE, "voucherLabel": None},
]
NAMES = ["2631", None, "", "F/2026 å-1", "__x__", "///", "F_1 _2", "x" * 60, "ab-" * 30, "Ö²½"]
PAIR = ("11111111-0000-4000-8000-000000000001", "22222222-0000-4000-8000-000000000002")


def run(export: str, cases: list[list[Any]], out: Path) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(out)], check=True)
  Path(f.name).unlink()


def record_pdf_text() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    run("renderPdf", [[case] for case in RENDERED], raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    pdf = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = " ".join(page.get_textpage().get_text_range() for page in pdf).split()
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  path = OUT / "setoff_note_pdf_text.expected.json.gz"
  with path.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


if __name__ == "__main__":
  run("setoffId", [[*PAIR, 0], [*PAIR, 1], [*PAIR, 12], [*reversed(PAIR), 0]], OUT / "setoff_id.expected.json.gz")
  run("setoffNoteFilename", [["2026-09-30", name] for name in NAMES], OUT / "setoff_note_filename.expected.json.gz")
  record_pdf_text()
