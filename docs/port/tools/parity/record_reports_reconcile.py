"""Records scripts/reconcile-reports.ts (reports.script.01) against Node (reports_reconcile_oracle.ts):

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_reconcile.py   # writes reconcile_company and reconcile_summary.expected.json.gz

reconcile_company: a scenario is a change to Accounted's report books (tests/fixtures/report-books.ts); the result holds the changed
rows and, as text, the JSON file the script writes for the company. reconcile_summary: findings.csv and summary.md over those files.
"""

import gzip
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"

AB, EF, FORENING = "aktiebolag", "enskild_firma", "ekonomisk_forening"
IB25 = "je-026"
BUILT_LATER = "2026-02-01T12:00:00+00:00"


def entry(entry_date: str, *lines: tuple[str, float, float], **columns: Any) -> dict[str, Any]:
  return {"entry_date": entry_date, "lines": [list(line) for line in lines], **columns}


def without_ib(year: str, entry_id: str) -> dict[str, Any]:
  """The year reads its derived IB."""
  return {"set": [["fiscal_periods", f"fp-{year}", {"opening_balance_entry_id": None}]], "remove": [entry_id]}


def not_closed(year: str, *closing: str) -> dict[str, Any]:
  """The year's resultatavslut never booked."""
  return {"set": [["fiscal_periods", f"fp-{year}", {"closing_entry_id": None, "is_closed": False}]], "remove": list(closing)}


COST = (("5010", 400.5, 0), ("1930", 0, 400.5))
SCENARIOS: dict[str, dict[str, Any]] = {
  # Books that agree with themselves, in every form and momsperiod.
  "clean-ab": {"form": AB, "momsPeriod": "quarterly", "shaped": ["je-011", "je-023", "je-035"]},
  "clean-ef": {"form": EF, "momsPeriod": "yearly", "shaped": ["je-012", "je-025", "je-038"]},
  "clean-forening": {"form": FORENING, "momsPeriod": "monthly", "shaped": ["je-011", "je-023", "je-035"]},
  "derived-ib": {"form": AB, **without_ib("2025", IB25)},
  # The saldobalans.
  "unbalanced-verifikat": {"form": AB, "entries": [entry("2024-06-01", ("1930", 100.55, 0), ("3001", 0, 100))]},
  "unbalanced-ib": {"form": AB, "entries": [], "set": [["journal_entry_lines", "jl-ib-2025-03", {"credit_amount": 25000.4}]]},
  "outside-years": {
    "form": AB,
    **without_ib("2025", IB25),
    "entries": [
      entry("2024-12-30", ("1930", 700, 0), ("3001", 0, 700), fiscal_period_id="fp-2025"),
      entry("2025-01-03", *COST, fiscal_period_id="fp-2024"),
    ],
  },
  "several-ib": {
    "form": AB,
    **without_ib("2025", IB25),
    "entries": [entry("2024-01-01", ("1940", 500, 0), ("2010", 0, 450), source_type="opening_balance")],
  },
  "ib-over-history": {
    "form": AB,
    "set": [["fiscal_periods", f"fp-{year}", {"opening_balance_entry_id": None}] for year in ("2023", "2024", "2025")],
    "remove": ["je-001", "je-014", IB25],
    "entries": [entry("2024-01-01", ("1940", 500, 0), ("2010", 0, 450), source_type="opening_balance")],
  },
  # Accounts whose class in the chart is not their first digit, and accounts outside every report.
  "chart-class": {
    "form": AB,
    "chart": [["1790", 2], ["9990", 9], ["3990", 9]],
    "entries": [
      entry("2025-06-01", ("1790", 300, 0), ("1930", 0, 300)),
      entry("2025-06-02", ("9990", 50.25, 0), ("1930", 0, 50.25)),
      entry("2025-06-03", ("1930", 75, 0), ("3990", 0, 75)),
    ],
  },
  # The result on its way to equity.
  "through-8999": {
    "form": AB,
    **not_closed("2025", "je-037"),
    "entries": [entry("2025-12-31", ("8999", 25876.25, 0), ("2099", 0, 25876.25))],
  },
  "through-8999-with-tax": {
    "form": AB,
    **not_closed("2025", "je-037"),
    "entries": [entry("2025-12-31", ("8999", 20876.25, 0), ("8910", 5000, 0), ("2512", 0, 5000), ("2099", 0, 20876.25))],
  },
  "8999-without-equity": {"form": AB, "entries": [entry("2025-11-30", ("8999", 1000, 0), ("1930", 0, 1000))]},
  "year-end-tax": {
    "form": AB,
    "entries": [entry("2024-12-31", ("8910", 3300, 0), ("2512", 0, 3300), source_type="year_end")],
  },
  "partial-transfer": {
    "form": AB,
    **not_closed("2025", "je-037"),
    "entries": [entry("2025-12-31", ("3001", 1500, 0), ("2099", 0, 1500))],
  },
  "owner-movements": {
    "form": EF,
    "entries": [entry("2025-06-30", ("2018", 0, 2500), ("1930", 2500, 0)), entry("2025-07-30", ("2013", 800.1, 0), ("5010", 0, 800.1))],
  },
  "linked-closing-of-another-day": {
    "form": AB,
    "remove": ["je-037"],
    "set": [["fiscal_periods", "fp-2025", {"closing_entry_id": "je-x0"}]],
    "entries": [entry("2025-12-30", ("3001", 30000, 0), ("5010", 0, 3000), ("2099", 0, 27000))],
  },
  # One year's IB against the UB before it.
  "prior-year-changed-later": {"form": AB, "entries": [entry("2024-11-01", *COST, created_at=BUILT_LATER)]},
  "ib-differs": {"form": AB, "entries": [entry("2024-11-01", *COST)]},
  "imported-ib-differs": {
    "form": AB,
    "entries": [entry("2024-11-01", *COST)],
    "set": [["journal_entries", IB25, {"import_batch_id": "00000000-0000-4000-8000-00000000abcd", "source_ordinal": 0, "source_content_hash": "0" * 64}]],
  },
  "second-ib-in-the-year": {
    "form": AB,
    "entries": [entry("2025-01-01", ("1940", 500, 0), ("2091", 0, 500), source_type="opening_balance")],
  },
  "prior-year-left-open": {"form": AB, **not_closed("2024", "je-025")},
  "result-missing-from-the-ib": {
    "form": AB,
    "remove": ["je-025"],
    "set": [
      ["fiscal_periods", "fp-2024", {"closing_entry_id": None, "is_closed": False}],
      ["journal_entry_lines", "jl-ib-2025-02", {"credit_amount": 5876.25}],
    ],
  },
  "prior-year-left-open-ef": {"form": EF, **not_closed("2024", "je-027")},
  "ib-on-a-result-account": {
    "form": AB,
    "set": [
      ["journal_entry_lines", "jl-ib-2025-03", {"account_number": "3001"}],
    ],
  },
  # The momsrapport.
  "moms-outside-rutor": {
    "form": AB,
    "momsPeriod": "quarterly",
    "shaped": ["je-011", "je-023", "je-035"],
    "chart": [["2617", 2], ["2643", 2]],
    "entries": [
      entry("2025-05-10", ("1930", 1250, 0), ("3001", 0, 1000), ("2617", 0, 250)),
      entry("2025-05-11", ("5010", 100, 0), ("2643", 25, 0), ("1930", 0, 125)),
    ],
  },
  "moms-on-2650": {
    "form": AB,
    "momsPeriod": "monthly",
    "shaped": ["je-011", "je-023", "je-035"],
    "entries": [
      entry("2025-05-10", ("1930", 1250, 0), ("3001", 0, 1000), ("2650", 0, 250)),
      entry("2025-05-20", ("5010", 200, 0), ("2650", 50, 0), ("1650", 0, 250)),
    ],
  },
  "mixed-settlement": {
    "form": AB,
    "momsPeriod": "quarterly",
    "shaped": ["je-011", "je-023", "je-035", "je-x0"],
    "entries": [entry("2025-11-10", ("2611", 500, 0), ("2650", 0, 400), ("3740", 0, 0.4), ("6570", 0, 99.6))],
  },
  "tagged-and-cutoff": {
    "form": AB,
    "momsPeriod": "yearly",
    "shaped": ["je-011", "je-023", "je-035"],
    "cutoffReversals": ["je-x1"],
    "entries": [
      entry("2025-10-01", ("2611", 300, 0), ("2650", 0, 300), source_type="vat_settlement"),
      entry("2025-10-02", ("2611", 200, 0), ("3001", 800, 0), ("1510", 0, 1000)),
    ],
  },
  "ib-counted-as-moms": {
    "form": AB,
    "momsPeriod": "quarterly",
    "shaped": ["je-011", "je-023", "je-035"],
    "chart": [["2617", 2]],
    # A migration mid-quarter: the IB is the only carrier of October's first days; one of them was reversed.
    "countedIb": ["je-x0", "je-x1"],
    "entries": [
      entry("2025-10-15", ("1930", 1100, 0), ("2611", 0, 1000), ("2617", 0, 100), source_type="opening_balance"),
      entry("2025-10-15", ("1930", 90, 0), ("2611", 0, 90), source_type="opening_balance", status="reversed"),
      entry("2025-10-16", ("1930", 0, 90), ("2611", 90, 0), source_type="storno", reverses_id="je-x1"),
    ],
  },
}


def record(export: str, name: str, cases: list[list[Any]]) -> list[dict[str, Any]]:
  out = OUT / f"{name}.expected.json.gz"
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_reconcile_oracle.ts", export, str(inputs), "--out", str(out)]
    subprocess.run([*command, "--conditions", "react-server"], check=True)
  return json.loads(gzip.decompress(out.read_bytes()))["cases"]


def main() -> None:
  recorded = record("company", "reconcile_company", [[{"key": key, **scenario}] for key, scenario in SCENARIOS.items()])
  results: dict[str, str] = {}
  for n, case in enumerate(recorded):
    result = json.loads(case["result"]["json"])
    # A company each, some of them not live.
    result["company"] |= {"id": f"{n:08d}", "archived": n % 5 == 1, "sandbox": n % 7 == 2, "migration_reset_source": n % 11 == 3}
    results[f"{n:08d}.json"] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
  record("summary", "reconcile_summary", [[results], [{}], [{"x.json": causes_in_every_order()}]])


def causes_in_every_order() -> str:
  """A result whose causes differ in each kind of character a cause has, for localeCompare's order of them."""
  company = {"id": "x", "name": "X", "org_number": None, "entity_type": None, "archived": False, "sandbox": False, "migration_reset_source": False}
  causes = ("ab", "a+b", "a", "a_b", "8a", "2650", "a2", "a+", "z")
  findings = [{"period_id": "", "period": "", "check": "vat_vs_26xx", "cause": cause, "amount": 0, "detail": {}} for cause in causes]
  return json.dumps({"company": company, "periods": [], "findings": findings, "ms": 0, "requests": 0})


if __name__ == "__main__":
  main()
