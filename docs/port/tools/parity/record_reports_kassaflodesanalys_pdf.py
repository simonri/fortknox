"""Records the words the kassaflödesanalys PDF prints (reports.api.05) against Node (reports_kassaflodesanalys_pdf_oracle.ts), over
reports Node made for cash_flow.expected.json.gz (record_reports_api01.py):

  docs/port/tools/parity/setup.sh                                                              # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_reports_kassaflodesanalys_pdf.py)

pypdfium2 comes from the API's environment, hence `uv run`. The react-pdf output is reduced to its words per page.
"""

import base64
import gzip
import json
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"

COMPANIES = (
  {"company_name": "Testbolaget AB", "org_number": "5566778899", "vat_number": "SE556677889901"},
  {"company_name": "Å & Ö <Bygg>", "org_number": None, "vat_number": None},
  {"company_name": None, "org_number": "5566778899", "vat_number": None},
)
STAMPS = ("2026-08-29T10:00:00Z", "2026-12-31T23:30:00+00:00", "2027-03-28T01:30:00.000Z")


def made_reports() -> list[dict[str, Any]]:
  cases = json.loads(gzip.decompress((OUT / "cash_flow.expected.json.gz").read_bytes()))["cases"]
  return [case["result"]["report"] for case in cases if "report" in case["result"]]


def current(report: dict[str, Any]) -> dict[str, Any]:
  return report["statement"]["current"]


def compared(report: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
  """The report with the statement of the year before beside it."""
  return {**report, "statement": {**report["statement"], "previous": current(before), "previous_status": "included"}}


def unreconciled(report: dict[str, Any]) -> dict[str, Any]:
  changed = deepcopy(report)
  current(changed)["reconciliation"] |= {"delta_calculated": -1_234.56, "mismatch_amount": 1_049.5, "is_reconciled": False}
  return changed


def broken_year(report: dict[str, Any]) -> dict[str, Any]:
  changed = deepcopy(report) | {"period_start": "2025-07-01", "period_end": "2026-06-30"}
  current(changed).update(period_start="2025-07-01", period_end="2026-06-30")
  return changed


def reports() -> list[dict[str, Any]]:
  made = made_reports()
  plain = made[:4]
  unclassified = [report for report in made if current(report)["unclassified_accounts"]]
  koncernkonto = [report for report in made if current(report)["likvida_medel"]["definition"]["koncernkonto_included"]]
  shared = [report for report in koncernkonto if current(report)["likvida_medel"]["ub"]["koncernkonto"]]
  return [
    *plain,
    *unclassified[:2],
    *shared[:2],
    compared(unclassified[2], unclassified[3]),
    compared(plain[0], shared[2]),
    compared(shared[3], plain[1]),
    compared(plain[2], unclassified[4]),
    unreconciled(plain[1]),
    unreconciled(compared(shared[0], unclassified[0])),
    broken_year(plain[3]),
    broken_year(compared(plain[0], broken_year(plain[1]))),
  ]


def main() -> None:
  args = [[report, COMPANIES[n % 3], STAMPS[n // 2 % 3]] for n, report in enumerate(reports())]
  with tempfile.TemporaryDirectory() as tmp:
    fixture, raw = Path(tmp) / "cases.json", Path(tmp) / "pdf.json"
    fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_kassaflodesanalys_pdf_oracle.ts", "renderPdf", str(fixture), "--out", str(raw)]
    subprocess.run(command, check=True)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    document = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = [page.get_textpage().get_text_range().split() for page in document]
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  with (OUT / "kassaflodesanalys_pdf.expected.json.gz").open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


if __name__ == "__main__":
  main()
