"""Records the words the balansrapport, resultatrapport and dimension cross PDFs print, and the owner's personnummer masked in
report JSON (reports.api.06), and the kundreskontra and leverantörsreskontra PDFs (reports.api.07), against Node (reports_operational_oracle.ts):

  docs/port/tools/parity/setup.sh                                                              # once
  (cd services/api && uv run python -I ../../docs/port/tools/parity/record_reports_operational.py)

pypdfium2 comes from the API's environment, hence `uv run`. The react-pdf output is reduced to its words per page. Every case
comes from a seeded generator, so a re-record against the same Accounted commit reproduces the files.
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
STAMP = "2026-08-29T10:00:00Z"
YEAR = {"start": "2026-01-01", "end": "2026-12-31"}

rng = random.Random(20261227)

COMPANIES = (
  {"company_name": "Testbolaget AB", "org_number": "5566778899", "vat_number": "SE556677889901"},
  {"company_name": "Å & Ö <Bygg>", "org_number": None, "vat_number": None},
  {"company_name": None, "org_number": "5566778899", "vat_number": None},
)
VOUCHERS = (None, [], [{"series": "A", "last_number": 214}, {"series": "B", "last_number": 37}])
NAMES = ("Företagskonto", "Räntekostnader", "Hyra <lokal> & el", "Försäljning 25%")


def kronor() -> float:
  return round(rng.choice((1, -1)) * rng.uniform(0, 10 ** rng.randint(0, 8)), 2)


def sums(*names: str) -> dict[str, float]:
  return {name: rng.choice((0, kronor(), kronor())) for name in names}


def section(number: int, depth: int = 0) -> dict[str, Any]:
  nested = depth == 0 and rng.random() < 0.5
  rows = [
    {"account_number": str(1000 + rng.randint(0, 1999)), "account_name": rng.choice(NAMES), **sums("year_ib", "ib", "ub", "period_change")}
    for _ in range(0 if nested else rng.randint(1, 3))
  ]
  return {
    "key": f"s{number}",
    "label": f"Rubrik {depth}{number}",
    "total_label": f"Summa rubrik {depth}{number}",
    **({"note": "Kontona kan inte placeras"} if rng.random() < 0.3 else {}),
    "rows": rows,
    "sections": [section(n, 1) for n in range(2)] if nested else [],
    **sums("subtotal_year_ib", "subtotal_ib", "subtotal_change", "subtotal_ub"),
  }


def balansrapport(n: int) -> dict[str, Any]:
  balanced = n % 2 == 0
  return {
    "report": {
      "groups": [
        {
          "class": klass,
          "class_label": label,
          "sections": [section(i) for i in range(rng.randint(1, 2))],
          **sums("subtotal_year_ib", "subtotal_ib", "subtotal_change", "subtotal_ub"),
        }
        for klass, label in ((1, "1 Tillgångar"), (2, "2 Eget kapital och skulder"))
      ],
      **sums("total_assets_ub", "total_equity_liabilities_ub", "beraknat_resultat"),
      "differens": 0 if balanced else kronor(),
      "is_balanced": balanced,
      "imbalance_diagnosis": {"message": "Balansrapporten balanserar inte."} if n % 4 == 1 else None,
      "period": YEAR,
      "latest_vouchers": VOUCHERS[n % 3],
    }
  }


def compared() -> dict[str, Any]:
  return {**sums("budget", "deviation"), "deviation_percent": rng.choice((None, 0, 12.45, -100, 1234.5))}


def resultatrapport(n: int) -> dict[str, Any]:
  with_budget = n % 2 == 1
  note = "Budget Budget 2026: 2026-01 till 2026-12"

  def row(account: str) -> dict[str, Any]:
    budget = {"budget": compared()} if with_budget and rng.random() < 0.8 else {}
    return {"account_number": account, "account_name": rng.choice(NAMES), **sums("current_period", "prior_period"), **budget}

  def subtotal() -> dict[str, Any]:
    return {**sums("subtotal_current", "subtotal_prior"), **({"subtotal_budget": compared()} if with_budget else {})}

  def subgroup(key: str, above: bool) -> dict[str, Any]:
    rows = [row(f"8{rng.randint(100, 999)}")]
    return {"key": key, "label": f"Block {key}", "total_label": f"Summa block {key}", "above_result_after_financial": above, "rows": rows, **subtotal()}

  groups: list[dict[str, Any]] = [
    {"class": 3, "class_label": "3 Rörelsens inkomster/intäkter", "rows": [row("3001"), row("3051")], **subtotal()},
    {"class": 8, "class_label": "8 Finansiella poster", "rows": [], "subgroups": [subgroup("a", True), subgroup("b", False)], **subtotal()},
  ]
  after = {"label": "Resultat efter finansiella poster", **sums("current", "prior"), **({"budget": compared()} if with_budget else {})}
  return {
    "report": {
      "groups": groups if n % 3 else groups[:1],
      "result_after_financial": after if n % 4 != 2 else None,
      **sums("net_result_current", "net_result_prior"),
      **({"net_result_budget": compared()} if with_budget else {}),
      "budget": {"id": "b", "name": "Budget 2026", "applied": True, "from_month": "2026-01", "to_month": "2026-12"} if with_budget else None,
      "period": YEAR,
      "prior_period": None if n % 4 == 3 else {"start": "2025-01-01", "end": "2025-12-31"},
      "latest_vouchers": VOUCHERS[n % 3],
    },
    **({"filterNote": "Filtrerad (dimension 6: P001), ej fullständig rapport"} if n % 2 == 0 else {}),
    **({"budgetNote": note} if with_budget else {}),
  }


def dimension_cross(n: int) -> dict[str, Any]:
  rows, columns = rng.randint(1, 6), (1, 5, 6, 7, 13, 14, 20)[n % 7]

  def values(prefix: str, count: int) -> list[dict[str, Any]]:
    tagged = [{"code": f"{prefix}{i}", "name": rng.choice((None, "", "Norr", "Söder"))} for i in range(count - 1)]
    return [*tagged, {"code": None, "name": None} if n % 2 else {"code": f"{prefix}X", "name": "Väst"}]

  return {
    "report": {
      "dim_a": {"sie_dim_no": "1", "name": "Avdelning"},
      "dim_b": {"sie_dim_no": "6", "name": "Projekt"},
      "accounts": {"from": "3000", "to": "8999"},
      "rows": values("K", rows),
      "columns": values("P", columns),
      "cells": [[rng.choice((0, kronor())) for _ in range(columns)] for _ in range(rows)],
      "row_totals": [kronor() for _ in range(rows)],
      "column_totals": [kronor() for _ in range(columns)],
      "total": kronor(),
      "period": YEAR,
    },
    "measureNote": "Belopp: resultatet, konto 3000-8999",
  }


def reskontra_cases() -> list[list[Any]]:
  return [["ReskontraPDF", {**reskontra(n), "company": COMPANIES[n % 3], "generatedAt": STAMP}] for n in range(12)]


def pdf_cases() -> list[list[Any]]:
  made = {"BalansrapportPDF": (balansrapport, 12), "ResultatrapportPDF": (resultatrapport, 12), "DimensionCrossPDF": (dimension_cross, 14)}
  return [[kind, {**make(n), "company": COMPANIES[n % 3], "generatedAt": STAMP}] for kind, (make, count) in made.items() for n in range(count)]


def reskontra(n: int) -> dict[str, Any]:
  buckets = ("current", "days_1_30", "days_31_60", "days_61_90", "days_90_plus", "total_outstanding")
  counterparty, prefix = (("Kund", "Kund"), ("Leverantör", "Leverantörs"))[n % 2]
  # Every third in kronor alone, every sixth without rows; one runs over several pages.
  count = 0 if n % 6 == 5 else 60 if n == 7 else rng.randint(1, 6)

  def invoice(i: int) -> dict[str, Any]:
    currency = "SEK" if n % 3 == 0 else rng.choice(("SEK", "EUR", "USD"))
    return {
      "counterparty": rng.choice(("Acme AB", "Å & Ö <Bygg>", "Norr")),
      "invoice_number": f"F{i:03d}",
      "invoice_date": "2026-05-01",
      "due_date": "2026-06-01",
      "outstanding": kronor(),
      "outstanding_sek": None if currency == "USD" else kronor(),
      "currency": currency,
      "days_overdue": rng.choice((-12, 0, 14, 365)),
    }

  return {
    "title": f"{prefix}reskontra",
    "counterpartyLabel": counterparty,
    "asOfDate": "2026-06-15",
    "aging": [{"name": f"Part {i}", **sums(*buckets)} for i in range(count)],
    "totals": {"name": "Summa", **sums(*buckets)},
    "unpaidCount": count,
    "unconvertedFxCount": n % 4 % 3,
    # The supplier ledger prints none.
    **({} if n % 4 == 3 and n != 7 else {"invoices": [invoice(i) for i in range(count)]}),
  }


def digits(count: int) -> str:
  return "".join(rng.choice("0123456789") for _ in range(count))


def mask_case() -> list[Any]:
  short, century = digits(10), rng.choice(("19", "20"))
  forms = [short, f"{short[:6]}-{short[6:]}", f"{short[:6]}+{short[6:]}", century + short, f"{century}{short[:6]}-{short[6:]}", f"{short[:6]} {short[6:]}"]
  noise = [digits(10), short[:9], f"9{short}9", "", "Ägare: Åsa", short[6:]]

  def words() -> str:
    return rng.choice((" ", "", "; ", " -> ")).join(rng.choice(forms + noise) for _ in range(rng.randint(1, 5)))

  def node(depth: int) -> Any:
    if depth == 0 or rng.random() < 0.4:
      return rng.choice((words(), words(), words(), None, True, 12.5, int(short)))
    if rng.random() < 0.5:
      return [node(depth - 1) for _ in range(rng.randint(0, 4))]
    return {rng.choice((f"k{i}", short)): node(depth - 1) for i in range(rng.randint(0, 4))}

  known = rng.choice([*forms, *forms, *forms, None, "", short[:9], "Org 12", digits(11)])
  return [node(3), known]


def record(export: str, args: list[list[Any]], out: Path, *, pdf: bool = False) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fixture, raw = Path(tmp) / "cases.json", Path(tmp) / "recorded.json"
    fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_operational_oracle.ts", export, str(fixture), "--out", str(raw)], check=True)
    recording = json.loads(raw.read_text())
  if pdf:
    for case in recording["cases"]:
      document = pdfium.PdfDocument(base64.b64decode(case["result"]))
      case["result"] = [page.get_textpage().get_text_range().split() for page in document]
  with out.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
    gz.write(json.dumps(recording, ensure_ascii=False, sort_keys=True).encode())


if __name__ == "__main__":
  record("renderPdf", pdf_cases(), OUT / "operational_pdf.expected.json.gz", pdf=True)
  record("redact", [mask_case() for _ in range(400)], OUT / "owner_mask.expected.json.gz")
  record("renderPdf", reskontra_cases(), OUT / "reskontra_pdf.expected.json.gz", pdf=True)
