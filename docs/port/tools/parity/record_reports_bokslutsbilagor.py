"""Records the bokslutsbilagor (reports.api.03) against Node (reports_bokslutsbilagor_oracle.ts): the report over seeded years and
the text of the PDF over some of those reports:

  docs/port/tools/parity/setup.sh                                                              # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_reports_bokslutsbilagor.py)

pypdfium2 comes from the API's environment, hence `uv run`. The react-pdf output is reduced to its words per page. The seed is
fixed, so a re-record reproduces the files byte for byte.
"""

import base64
import gzip
import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"

BALANSDAG = "2026-12-31"
DAYS = (BALANSDAG, BALANSDAG, "2026-11-30", "2026-03-31")
TIMES = ("2027-01-10T08:00:00Z", "2026-12-31T23:30:00+00:00", "2026-03-29T01:30:00+00:00", "2026-10-25T00:30:00+00:00")
PEOPLE = ("user-1", "user-2", "user-3")
NOTES = (None, None, "", "Enligt engagemangsbesked → kontrollerat", "Diff −12,50, se & jämför <bilaga>")
NAMES = ("Banklån", "Kundfordringar", "Lån → aktieägare", "Å & Ö <konto>", "Övriga skulder med ett ganska långt namn för radbrytning")
BANKS = tuple(f"bank:{n}1111111-1111-4111-8111-111111111111" for n in (1, 2))
PROVIDERS = ("1510", "2440", "2920", "2940")
MANUAL = (*PROVIDERS, "1385", "2010", "2350", "2350", "2510")
GROUPS = ("avstamning", "periodisering", "vardering", "dispositioner", "kontroll", "rapportering", "annat")


class Years:
  def __init__(self, seed: int) -> None:
    self.rng = random.Random(seed)

  def amount(self) -> float:
    """Whole öre: every amount comes out of a numeric(15,2) column or round_ore."""
    return self.rng.choice((0, 0.01, -0.01, self.rng.randint(-3_000_000, 3_000_000) / 100, float(self.rng.randint(-900_000, 900_000))))

  def signoff(self, key: str, day: str, number: int) -> dict[str, Any]:
    pick = self.rng.choice
    return {
      "id": f"signoff-{number}",
      "account_key": key,
      "through_date": day,
      "external_balance": pick((None, self.amount())),
      "ledger_balance": pick((None, self.amount(), self.amount())),
      "unexplained_difference": pick((None, 0, self.amount())),
      "note": pick(NOTES),
      "signed_by": pick(PEOPLE),
      "signed_at": pick(TIMES),
      "reopened_at": None,
      "reopened_by": None,
      "reopen_reason": None,
    }

  def attachment(self, key: str, number: int) -> dict[str, Any]:
    pick = self.rng.choice
    removed = pick((False, False, True))
    return {
      "id": f"file-{number}",
      "account_key": key,
      "through_date": pick(DAYS),
      "file_name": pick((f"engagemangsbesked-{number}.pdf", f"saldo → {number}.xlsx")),
      "mime_type": "application/pdf",
      "size_bytes": 1234,
      "storage_bucket": "documents",
      "storage_path": f"x/{number}",
      "sha256": f"{number:02x}" * 32,
      "note": pick(NOTES),
      "uploaded_by": pick(PEOPLE),
      "uploaded_at": pick(TIMES),
      "removed_at": pick(TIMES) if removed else None,
      "removed_by": pick(PEOPLE) if removed else None,
      "removed_reason": pick(NOTES) if removed else None,
    }

  def checklist(self) -> dict[str, Any] | None:
    pick = self.rng.choice
    if self.rng.random() < 0.1:
      return None
    items = []
    for number in range(self.rng.randint(0, 9)):
      by = pick((None, *PEOPLE))
      items.append(
        {
          "key": f"item_{number}",
          "group": pick(GROUPS),
          "label_sv": f"Steg {number} → klart",
          "label_en": f"Step {number}",
          "auto": False,
          "auto_state": None,
          "stored_state": None,
          "effective_state": pick(("done", "not_applicable", "open")),
          "note": pick(NOTES),
          "done_by": by,
          "done_at": pick((None, *TIMES)) if by else None,
        }
      )
    states = [item["effective_state"] for item in items]
    summary = {"total": len(items), **{state: states.count(state) for state in ("done", "not_applicable", "open")}}
    return {"items": items, "summary": summary}

  def year(self) -> dict[str, Any]:
    pick, chance = self.rng.choice, self.rng.random
    accounts = [{"account_key": key, "kind": "bank", "account_number": pick(("1930", "1940"))} for key in BANKS if chance() < 0.7]
    accounts += [{"account_key": "skattekonto", "kind": "skattekonto", "account_number": "1630"}] if chance() < 0.6 else []
    numbers = sorted({n for n in MANUAL if chance() < 0.6})
    accounts += [{"account_key": f"manual:{n}", "kind": "manual", "account_number": n} for n in numbers]
    self.rng.shuffle(accounts)
    accounts = [{**account, "name": pick(NAMES), "currency": "SEK"} for account in accounts]
    keys = [account["account_key"] for account in accounts]
    held = sorted({account["account_number"] for account in accounts if chance() < 0.85})
    balances = [{"account_number": n, "opening_balance": self.amount(), "movement": self.amount(), "closing_balance": self.amount()} for n in held]
    specified = [{"account_number": n, "amount": self.amount(), "unconverted_fx_count": 0} for n in PROVIDERS if chance() < 0.8]
    latest = [self.signoff(key, pick(DAYS), n) for n, key in enumerate(keys) if chance() < 0.7]
    on_day = [self.signoff(key, BALANSDAG, 50 + n) for n, key in enumerate(keys) if chance() < 0.4]
    attachments = [self.attachment(pick(keys), n) for n in range(self.rng.randint(0, 12))] if keys else []
    return {
      "period": {"id": "period-1", "name": "Räkenskapsår 2026", "period_start": "2026-01-01", "period_end": BALANSDAG} if chance() < 0.97 else None,
      "company": pick(
        (
          {"name": "Å & Ö <Bygg> AB", "org_number": "5577889909"},
          {"name": "Firman → Bo", "org_number": None},
          {"name": None, "org_number": "12345"},
          None,
        )
      ),
      "accounts": accounts,
      "balances": balances if chance() < 0.9 else None,
      "specifications": specified,
      "latest": latest if chance() < 0.92 else None,
      "on_day": on_day if chance() < 0.92 else None,
      "attachments": attachments if chance() < 0.92 else None,
      "checklist": self.checklist(),
      "labels": pick(({"user-1": "yasemin@example.se", "user-2": "Bo → Berg"}, {}, None)),
      "app_version": pick((None, "1.2.3")),
      "generated_at": "2027-01-15T10:00:00.000Z",
    }


def run(export: str, args: list[list[Any]], out: Path) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fixture = Path(tmp) / "cases.json"
    fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_bokslutsbilagor_oracle.ts", export, str(fixture), "--out", str(out)]
    subprocess.run(command, check=True)


def record_pdf_text(reports: list[dict[str, Any]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    raw = Path(tmp) / "pdf.json"
    run("renderPdf", [[report] for report in reports], raw)
    recording = json.loads(raw.read_text())
  for case in recording["cases"]:
    document = pdfium.PdfDocument(base64.b64decode(case["result"]))
    case["result"] = [page.get_textpage().get_text_range().split() for page in document]
  lines = ",\n".join(json.dumps(case, ensure_ascii=False, sort_keys=True) for case in recording.pop("cases"))
  head = json.dumps(recording, ensure_ascii=False, sort_keys=True)[:-1]
  with (OUT / "bokslutsbilagor_pdf.expected.json.gz").open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(f'{head}, "cases": [\n{lines}\n]}}\n'.encode())


def main() -> None:
  years = Years(seed=20261226)
  out = OUT / "bokslutsbilagor_reports.expected.json.gz"
  run("report", [[years.year()] for _ in range(150)], out)
  made = [case["result"] for case in json.loads(gzip.decompress(out.read_bytes()))["cases"]]
  record_pdf_text([report for report in made if report][:12])


if __name__ == "__main__":
  main()
