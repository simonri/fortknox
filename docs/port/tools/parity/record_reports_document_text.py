"""Records the text of the systemdokumentation and semesterskuld documents against Node (reports_document_text_oracle.ts):

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_reports_document_text.py     # writes systemdokumentation_text and semesterskuld_text.expected.json.gz

The systemdokumentation's facts are those of record_reports_api02.py with names holding an arrow, a true minus and hard and narrow
spaces, so a re-record against the same Accounted commit reproduces the files.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import record_reports_api02 as api02

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261229)

ODD = ["Kassa → bank − x", "Claude → bokföring", "Smal\u202frad", "Hård\u00a0rad", "Tunn\u2009rad − 1", "Bo → Berg − X"]


def systemdokumentation_case(number: int) -> list[Any]:
  (facts,) = api02.systemdokumentation_case(number)
  if facts["company"]["name"]:
    facts["company"]["name"] = rng.choice(["Test AB", *ODD])
  facts["period"]["name"] = rng.choice(["2026", "2025 − 2026"])
  for rows, column in (("accounts", "account_name"), ("apiKeys", "name"), ("cashAccounts", "name"), ("dimensions", "name")):
    for row in facts[rows]:
      if row[column] and rng.random() < 0.5:
        row[column] = rng.choice(ODD)
  facts["accounts"][0]["sru_code"] = "7281"
  facts["labels"] = {f"u{n}": rng.choice(ODD) for n in range(4)}
  if facts["settings"] and facts["settings"]["voucher_series_labels"]:
    facts["settings"]["voucher_series_labels"] = {"K": rng.choice(ODD), "A": rng.choice(ODD)}
  if facts["collections"]:
    facts["collections"]["display_name"] = rng.choice(ODD)
  return [facts]


def kronor(top: int) -> float:
  return rng.choice([0, rng.randint(-top * 100, top * 100) / 100])


def semesterskuld_case(number: int) -> list[Any]:
  def row(n: int) -> dict[str, Any]:
    days = {f"vacationDays{column}": rng.choice([0, 25, 12.5, -1.25, 1234.5]) for column in ("Entitled", "Taken", "Remaining", "Saved")}
    amounts = {column: kronor(60_000) for column in ("dayValue", "computedLiability", "computedAvgifter")}
    return {"employeeId": f"e{n}", "employeeName": rng.choice(["Anna Ek", *ODD]), **days, "liabilityDays": rng.choice([0, 30.333]), **amounts}

  report = {
    "asOfDate": "2026-06-30",
    "vacationYearStart": "2026-04-01",
    "rows": [row(n) for n in range(number % 4)],
    "totals": {
      **{column: kronor(2_000_000) for column in ("computedLiability", "computedAvgifter", "computedTotal")},
      "advanceVacationDebt": rng.choice([0, 4500, -1200.5]),
    },
  }
  booked = ("booked2920", "booked2940", "computedDifference2920", "computedDifference2940")
  check = rng.choice([None, {column: kronor(100_000) for column in booked}])
  return [report, check, {"name": rng.choice(["Test AB", "", *ODD]), "org_number": rng.choice(["5560000175", None])}]


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}, ensure_ascii=False))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_document_text_oracle.ts", function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  record("systemdokumentationText", [systemdokumentation_case(n) for n in range(40)], "systemdokumentation_text.expected.json.gz")
  record("semesterskuldText", [semesterskuld_case(n) for n in range(60)], "semesterskuld_text.expected.json.gz")


if __name__ == "__main__":
  main()
