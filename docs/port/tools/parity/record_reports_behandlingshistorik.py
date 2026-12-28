"""Records the behandlingshistorik's category labels, the text of its PDF, its events and whole reports (reports.api.03) against Node
(reports_behandlingshistorik_oracle.ts), the rows from behandlingshistorik_cases.py:

  docs/port/tools/parity/setup.sh                                                              # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_reports_behandlingshistorik.py)

pypdfium2 comes from the API's environment, hence `uv run`. The react-pdf output is reduced to its words per page. The cases are
fixed, so a re-record reproduces the files byte for byte.
"""

import base64
import gzip
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium

sys.path.insert(0, str(Path(__file__).resolve().parent))
from behandlingshistorik_cases import DESCRIPTIONS, IDS, Rows

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
CATEGORIES = ["verifikation", "kontoplan", "installningar", "period", "import", "atkomst", "arkiv", "beslut", "ovrigt"]


def event(number: int, category: str, at: str, **values: Any) -> dict[str, Any]:
  return {
    "id": f"ev-{number}",
    "occurred_at": at,
    "category": category,
    "code": "journal_entry.committed",
    "event": "Verifikation bokförd",
    "object": f"A{number}",
    "actor": {"type": "user", "user_id": "user-1", "label": "anna@example.se"},
    "details": ["Datum: 2026-03-09", "Text: Hyra mars", "Källa: Manuell"],
    "source": "journal_entries",
    "count": 1,
    **values,
  }


def report(events: list[dict[str, Any]], **values: Any) -> dict[str, Any]:
  return {
    "company": {"name": "Testbolaget AB", "org_number": "5566778899"},
    "period": {"id": "p", "name": "Räkenskapsår 2026", "start": "2026-01-01", "end": "2026-12-31"},
    "range": {"from": "2026-01-01", "to": "2026-12-31"},
    "mode": "fiscal_year",
    "generated_at": "2026-08-21T12:00:00.000Z",
    "app_version": "abc123def456",
    "total_events": len(events),
    "by_category": {c: sum(e["category"] == c for e in events) for c in CATEGORIES},
    "events": events,
    "category_filter": None,
    **values,
  }


def report_cases() -> list[dict[str, Any]]:
  verified = {"role": "authenticated", "user_id": "user-1", "label": "Inloggad användare: anna@example.se"}
  mixed = [
    *(event(n, c, f"2026-0{n}-05T08:00:00.000Z", event=f"Ändring {n}", object=None if n % 2 else f"{n} konton") for n, c in enumerate(CATEGORIES, 1)),
    event(20, "installningar", "2026-03-29T01:30:00.000Z", object=None, details=["Momsperiod: Kvartal → Helår", "Belopp: −1 200,00"]),
    event(21, "verifikation", "2026-10-25T00:30:00.000Z", verified=verified),
    event(22, "verifikation", "2026-12-31T23:30:00.000Z", actor={"type": "system", "user_id": None, "label": "Systemet"}, details=[]),
    event(23, "beslut", "2026-10-25T01:30:00.000Z", object="Bank → 1930", verified={**verified, "label": "Applikationsservern (service_role)"}),
    event(24, "verifikation", "inte en tid"),
  ]
  long = [event(n, "verifikation", f"2026-03-{1 + n % 28:02d}T08:00:00.000Z", details=[f"Text: Rad {n}", "Källa: Bank"]) for n in range(220)]
  return [
    report(mixed),
    report([], app_version=None, company={"name": "", "org_number": None}, mode="date_range", range={"from": "2026-03-01", "to": "2026-03-31"}),
    report(mixed[:1], category_filter=["verifikation", "ovrigt"], company={"name": "Å & Ö <Bygg> AB", "org_number": "165566778899"}),
    report([], category_filter=[], app_version="", company={"name": "Firman", "org_number": "12345"}),
    report(long),
  ]


def run(export: str, args: list[list[Any]], out: Path) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fixture = Path(tmp) / "cases.json"
    fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_behandlingshistorik_oracle.ts", export, str(fixture), "--out", str(out)]
    subprocess.run(command, check=True)


def record_pdf_text() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    run("renderPdf", [[r] for r in report_cases()], raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    document = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = [page.get_textpage().get_text_range().split() for page in document]
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  with (OUT / "behandlingshistorik_pdf.expected.json.gz").open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


def record_events() -> None:
  accounted = Path(os.environ.get("PARITY_DIR") or Path.home() / ".cache/fortknox/accounted-parity")
  rows = Rows(accounted, seed=20261226)
  linked = rows.year()["linked"]
  entries = [rows.entry(n) for n in (1, 2)]
  audited = [[rows.audit(table), linked, entries] for table in [*rows.tables, "salary_payroll_config", "webhooks"] for _ in range(70)]
  run("auditEvent", audited, OUT / "behandlingshistorik_events.expected.json.gz")
  run("report", [[rows.year()] for _ in range(45)], OUT / "behandlingshistorik_reports.expected.json.gz")
  run("constants", [[]], OUT / "behandlingshistorik_constants.expected.json.gz")
  doors = [f"staged-approval.1;approver=x;door={door}" for door in ("mcp_chat", "mcp_view", "web", "", "mcp_chat;door=web")]
  grant = "55555555-5555-4555-8555-555555555555"
  grants = [f"grant.{r};grant_id={g};grant_version={v}" for r in ("1", "2", "") for g in (grant, "x", grant.upper()) for v in ("2", "02", "0", "x")]
  policies = [None, "", "direct-booking.1;door=mcp_chat", "staged-approval.1", *doors, *grants, f"{grants[0]};x=1", f"x{grants[0]}"]
  run("versions", [[policy] for policy in policies], OUT / "behandlingshistorik_versions.expected.json.gz")
  ids = [
    f"{a}{b}"
    for a in ("entry:", "audit:", "sie:", "Sie:", "sie-", "")
    for b in (*IDS, "", "10", "9", "a1", "A1", "aB", "Ab", "1a", "s1:undone", "s1", "s1:replaced")
  ]
  symbols = [f"a{chr(code)}b" for code in range(32, 127)] + [chr(code) for code in range(32, 127)]
  run("collate", [[ids], [symbols], [[d for d in DESCRIPTIONS if d and d.isascii()]]], OUT / "behandlingshistorik_collation.expected.json.gz")
  run("sheets", [[report_cases()[n]] for n in (0, 1)], OUT / "behandlingshistorik_sheets.expected.json.gz")


def main() -> None:
  run("categoryLabels", [[]], OUT / "behandlingshistorik_labels.expected.json.gz")
  printed = ["Momsperiod: Kvartal → Helår", "−1 200,00", "åäö ÅÄÖ … ·", "→→ −− - – —", ""]
  run("printed", [[value] for value in printed], OUT / "behandlingshistorik_printed.expected.json.gz")
  record_pdf_text()
  record_events()


if __name__ == "__main__":
  main()
