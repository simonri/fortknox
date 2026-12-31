"""Record the fixtures of arkiv.api.02 part 2 from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_arkiv_api02_part2.py     # writes tests/parity/arkiv/*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from record_arkiv_api01 import OUT

HERE = Path(__file__).resolve().parent
TODAYS = ["2026-10-01", "2026-03-31", "2026-08-31", "2028-02-29"]
# Whole krona and quarters: exact in a double, so Accounted's sums carry no drift the port's Decimals lack.
AMOUNTS = [0.25, 99.5, 4625, 10417, 12500, 500000]

WORDINGS = [
  "helt beskattningsår",
  "Kvartal",
  "varje månad",
  "tre månader",
  "Tremånadersvis",
  "en gång var tredje månad",
  "JANUARI 2026",
  "helår",
  "ÅRSVIS",
  "yearly",
  "quarterly",
  "monthly",
  "every three months",
  "Bokslutsmetoden",
  "kontantmetoden",
  "faktureringsmetoden",
  "Accrual",
  "Cash basis",
  "okänd",
  "",
  "0101 - 1231",
  "0501-0430",
  "0701\u20130630",
  "1301-1231",
  "0001-1231",
  "kalenderår",
  "20260101-20261231",
]
FACTS: dict[str, list[str]] = {
  "legal_name": ["Exempelbolaget AB", " EXEMPELBOLAGET  AB ", "Annat AB", " "],
  "org_number": ["5560167452", "556016-7452", "165560167452", "5560167453", "BE0123456789", "okänt"],
  "f_skatt": ["approved", "not_approved", "ja"],
  "vat_registered": ["yes", "no", "x"],
  "employer_registered": ["yes", "no"],
  "vat_period": WORDINGS,
  "vat_method": WORDINGS,
  "fiscal_year": WORDINGS,
  "board": ["Anna Exempel"],
}
SETTINGS: dict[str, list[Any]] = {
  "company_name": [None, "Exempelbolaget AB"],
  "org_number": [None, "556016-7452", "", "5560167452"],
  "f_skatt": [None, True, False],
  "vat_registered": [None, True, False],
  "employer_registered": [None, True, False],
  "moms_period": [None, "monthly", "quarterly", "yearly"],
  "accounting_method": [None, "cash", "accrual"],
  "fiscal_year_start_month": [None, 1, 5],
}


def ident(rng: random.Random) -> str:
  """An id as Postgres writes a uuid, from few enough that two rows can share its first eight digits."""
  return f"{rng.randrange(16**2):08x}-0000-4000-8000-{rng.randrange(16**12):012x}"


def day(rng: random.Random, today: str, first: int, last: int) -> str:
  return (date.fromisoformat(today) + timedelta(days=rng.randint(first, last))).isoformat()


def mismatch_case(rng: random.Random) -> list[Any]:
  facts = [
    {
      "id": ident(rng),
      "predicate": predicate,
      "value_text": rng.choice(values),
      "source_document_id": rng.choice([None, ident(rng)]),
      "sources": rng.choice([None, [], [{}], [{"page": 2}, {"page": 3}]]),
    }
    for predicate, values in FACTS.items()
    for _ in range(rng.choice([0, 1, 1, 2]))
  ]
  rng.shuffle(facts)
  return [facts, {name: rng.choice(values) for name, values in SETTINGS.items()}]


def agreement(rng: random.Random, today: str) -> dict[str, Any]:
  return {
    "id": ident(rng),
    "kind": rng.choice(["loan", "rental", "shareholder", "employment", "subscription"]),
    "title": rng.choice(["Avtal", "Lån 500050956"]),
    "status": rng.choice(["active", "active", "active", "ended"]),
    "starts_on": rng.choice([None, "2026-02-02"]),
    "ends_on": rng.choice([None, day(rng, today, -5, 70), day(rng, today, 58, 62), today]),
    "amount": rng.choice([None, 0, 10417, 12500.5]),
    "principal": rng.choice([None, None, 500000]),
    "notice_months": rng.choice([None, None, 0, 3]),
    "counterparty_party_id": rng.choice([None, "p-1"]),
    "counterparty_name": rng.choice([None, "", " Almi ", "ALMI", "p-1"]),
  }


def agreements_case(rng: random.Random) -> list[Any]:
  today = rng.choice(TODAYS)
  return [[agreement(rng, today) for _ in range(rng.choice([0, 1, 8, 40]))], today]


def documents_case(rng: random.Random) -> list[Any]:
  contents = [
    {"document_id": ident(rng), "file_name": f"fil {i}.pdf", "content_sha256": rng.choice([None, "", "abc", "d" * 64, "e" * 64])}
    for i in range(rng.randint(0, 9))
  ]
  jobs = [
    {
      "document_id": rng.choice(["x", "y", "z"]),
      "file_name": "scan.pdf",
      "kind": rng.choice(["read", "classify"]),
      "last_error": rng.choice([None, "", "boom", "å" * 201, "🍕" * 150]),
    }
    for _ in range(rng.randint(0, 4))
  ]
  return [contents, jobs]


def expected_case(rng: random.Random) -> list[Any]:
  today = rng.choice(TODAYS)
  accounts = rng.sample(["2350", "2359", "2360", "2395", "2840", "2850", "8410", "8419", "8420", "5010", "5019", "5020"], rng.randint(1, 6))
  lines = []
  for _ in range(rng.choice([0, 3, 8, 25])):
    debit, credit = rng.choice([(rng.choice(AMOUNTS), 0), (0, rng.choice(AMOUNTS))])
    lines.append([rng.choice(accounts), day(rng, today, rng.choice([-500, -200]), 5), debit, credit])
  return [lines, [agreement(rng, today) for _ in range(rng.choice([0, 0, 1, 3]))], today]


def autonomy_case(rng: random.Random) -> list[Any]:
  audits = [{"changed": False}] * rng.choice([1, 20, 60]) + [{"changed": True}, {}, None, "x", 0, {"changed": "ja"}]
  return [
    [
      {"schema_type": rng.choice(["receipt", "receipt", "agreement.loan", "", None]), "detail": rng.choice([None, "x", [], {}, *([{"audit": a} for a in audits])])}
      for _ in range(rng.choice([5, 15, 80, 200]))
    ]
  ]


TYPES = ["", "untyped", "receipt", "agreement.loan", "other", "agreements", "authority", "corporate", "receipts", "supplier_invoices"]
TYPES += ["customer_invoices", "bank_statements", "booked", "spaceship", "Receipt"]


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:arkiv_api02_part2_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(20270101)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "rules", "expectation_rules", [[]])
    record(tmp, "wording", "settings_wording", [[text] for text in WORDINGS])
    record(tmp, "mismatches", "settings_mismatches", [mismatch_case(rng) for _ in range(150)])
    record(tmp, "agreements", "agreement_findings", [agreements_case(rng) for _ in range(80)])
    record(tmp, "documents", "document_findings", [documents_case(rng) for _ in range(80)])
    record(tmp, "expected", "expected_documents", [expected_case(rng) for _ in range(250)])
    record(tmp, "autonomy", "autonomy", [autonomy_case(rng) for _ in range(60)])
    record(tmp, "types", "record_types", [[type_] for type_ in TYPES])
    record(tmp, "emptyMap", "empty_map", [[True], [False]])


if __name__ == "__main__":
  main()
