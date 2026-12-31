"""Record the fixtures of arkiv.api.02 part 1 from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_arkiv_api02_part1.py     # writes tests/parity/arkiv/*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from record_arkiv_api01 import DAYS, OUT, SCHEMAS, derive_case

HERE = Path(__file__).resolve().parent
TODAY = "2026-10-01"
AMOUNTS = [0.01, 99.5, 545, 1234.56, 2331, 10417.33, 12500, 30000, 400000]
UUIDS = ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"]

BANK_TEXTS = [
  "ALMI FÖRETAG Autogiro",
  "ALMI FÖRETAG",
  "MR Cake Stockholm K3667 Kortköp",
  "WISPR           K3667 Kortköp/",
  "ANTHROPIC* CLAUDE SUB SAN FRANCISCO",
  "Anthropic, PBC",
  "Framer B.V.",
  "Higgsfield Inc.",
  "Apple Retail Sweden AB",
  "1260424603197 Pris betalning",
  "LÖN Juli Emil Överföring VIA Internet",
  "Utbetalning",
  "Eget uttag",
  "FIGMA",
  "Nordic Office Oy AB",
  "Swish Ågren & Öberg HB",
  "SKATTEVERKET",
  "ab",
  "🍕ab Pizzeria",
  "",
]

OTHER_RECORDS: dict[str, dict[str, list[Any]]] = {
  "registration.bolagsverket": {
    "company_name": ["Exempelbolaget AB"],
    "org_number": ["5560167452"],
    "share_capital": [25000, 50000.5],
    "share_count": [500],
    "board_members": ["A, B"],
    "fiscal_year": ["0101 - 1231"],
  },
  "decision.skatteverket": {
    "f_skatt": ["approved"],
    "f_skatt_from": [*DAYS, 20250101],
    "vat_registered": ["yes", "no"],
    "vat_from": DAYS,
    "vat_period": ["kvartal"],
    "employer_registered": ["yes"],
    "employer_from": DAYS,
  },
  "minutes.agm": {"decisions": ["Utdelning"], "dividend_amount": [100000], "board_elected": ["A"], "auditor_elected": ["B"], "meeting_date": DAYS},
  "annual_report": {"revenue": [1200000], "net_result": [-5000.25], "equity": [75000], "fiscal_year_start": DAYS, "fiscal_year_end": DAYS},
  "filing.bolagsverket": {"changes_summary": ["Ny styrelse"], "filed_on": DAYS},
  "generic": {"total_amount": [5]},
}
SCHEMAS.update(OTHER_RECORDS)


def day(rng: random.Random, first: int, last: int) -> str:
  """A day `first` to `last` days from TODAY."""
  return (date.fromisoformat(TODAY) + timedelta(days=rng.randint(first, last))).isoformat()


# Whole multiples of 8 öre, so no mean of a few months lands on an exact half öre: there the port's Decimals round the half
# Accounted's doubles sometimes miss by their last bit.
SOURCE_AMOUNTS = [0.08, 99.52, 1234.56, 2331.04, 10417.36, 12500, 30000, 400000]


def company_case(rng: random.Random) -> list[Any]:
  accounts = ["2359", "3010", "3740", "3999", "4010", "5010", "5420", "6570", "7010", "7210", "7399", "7510", "7999"]
  lines = []
  for _ in range(rng.choice([0, 5, 30, 60])):
    debit, credit = rng.choice([(rng.choice(SOURCE_AMOUNTS), 0), (rng.choice(SOURCE_AMOUNTS), 0), (0, rng.choice(SOURCE_AMOUNTS))])
    lines.append([rng.choice(accounts), day(rng, -400, 20), debit, credit])
  loans = [
    {"account": a, "balance": rng.choice([-1, 1, 1]) * rng.choice(SOURCE_AMOUNTS)} for a in rng.sample(["2350", "2359", "2320", "2841"], rng.randint(0, 3))
  ]
  tic = {
    "sniCodes": rng.choice([None, [], [{"code": "62010", "name": "Dataprogrammering"}, {"code": "64920"}, {"name": "utan kod"}]]),
    "beneficialOwners": rng.choice([None, [{"name": "Anna Exempel", "extentDescription": "100 %"}, {"name": "Bo"}, {"extentDescription": "x"}]]),
    "employeeRange": rng.choice([None, "", "Inga anställda"]),
  }
  return [
    {
      "today": rng.choice([TODAY, "2026-02-28", "2028-02-29"]),
      "lines": lines,
      "loanBalances": loans,
      "account_names": {"5420": "Programvaror", "7210": "Löner till tjänstemän"},
      "activeEmployees": rng.choice([None, 0, 2]),
      "accountingMethod": rng.choice([None, "cash", "accrual"]),
      "fiscalYearStartMonth": rng.choice([None, *range(1, 13)]),
      "tic": rng.choice([None, tic, tic]),
      "bankConnections": rng.choice([[], [{"bank_name": "Swedbank", "created_at": "2026-02-01T10:00:00+00:00"}, {"bank_name": None, "created_at": "x"}]]),
      "counterparties": [
        {"name": f"Part {i}", "flow": rng.choice([0, *SOURCE_AMOUNTS]), **({"ref": f"party:{i}"} if rng.random() < 0.8 else {})}
        for i in range(rng.randint(0, 9))
      ],
      "held": rng.choice([[], ["fiscal_year"], ["fiscal_year", "board", "accounting_method"]]),
    }
  ]


def proposal_case(rng: random.Random) -> list[Any]:
  evidence = {
    "document_id": rng.choice([*UUIDS, *UUIDS, "x"]),
    "page": rng.choice([1, 2, None, 0, 1.5]),
    "quote": rng.choice(["sex månader", None, "x" * 301]),
  }
  params = {
    "subject_kind": rng.choice(["company", "agreement", "party", "person"]),
    "subject_id": rng.choice([*UUIDS, *UUIDS, "nope", 7]),
    "predicate": rng.choice(["notice_months", "vat_period", "Notice", "x", None]),
    "value": rng.choice([6, 6.5, "kvartal", " kvartal ", "", " ", "x" * 2001, None, True, {"a": 1}]),
    "valid_from": rng.choice([None, "2026-01-01", "2026-1-1"]),
    "valid_to": rng.choice([None, "2026-12-31", "igår"]),
    "rationale": rng.choice(["Tillägget sänker uppsägningstiden.", " x ", " ", "x" * 1001]),
    "evidence": rng.choice([None, evidence, evidence]),
  }
  for name in list(params):
    if rng.random() < 0.07:
      del params[name]
  return [params]


def valid_proposals(rng: random.Random) -> list[list[Any]]:
  """One field at a time off an otherwise valid proposal, so every field's own complaint is the first."""
  valid = {"subject_kind": "company", "subject_id": UUIDS[0], "predicate": "vat_period", "value": "kvartal", "rationale": "x"}
  cases = [[valid]]
  for _ in range(400):
    changed = proposal_case(rng)[0]
    name = rng.choice(list(changed) or ["value"])
    cases.append([{**valid, name: changed.get(name)}])
  return cases


ACCOUNTS = ["1930", "2081", "2320", "2359", "2610", "2640", "2710", "3010", "4010", "5010", "5420", "6540", "7010", "7210", "7510", "8410"]
DOC_TYPES = [
  None,
  "receipt",
  "supplier_invoice",
  "bank_statement",
  "minutes.agm",
  "agreement.loan",
  "registration.bolagsverket",
  "decision.skatteverket",
  "unheard_of",
]
FACTS = [
  ("vat_registered", "yes"),
  ("vat_period", "kvartal"),
  ("employer_registered", "yes"),
  ("f_skatt", "approved"),
  ("fiscal_year", "0101 - 1231"),
  ("share_capital", "25000"),
  ("org_number", "5560167452"),
  ("board", "🏠" * 45),
  ("monthly_salary_cost", "70 000 kr/mån"),
  ("revenue_12m", "80 000 kr"),
  ("loan_balance", "400 000 kr"),
  ("monthly_cost_baseline", "5420: typiskt 1 985 kr/mån"),
  ("top_counterparty", "Almi: 2 331 kr"),
  ("sni_codes", "62010"),
]
DEADLINES = [
  ("Momsdeklaration", "tax", "moms_quarterly"),
  ("Arbetsgivardeklaration", "tax", "agi"),
  ("Årsredovisning till Bolagsverket", "bolagsverket", None),
  ("Preliminär skatt", "tax", "f_skatt"),
  ("Inkomstdeklaration", "ANNUAL_return", None),
  ("Eget", "other", None),
]


def graph_case(rng: random.Random, *, parties: int, entries: int, today: str = TODAY) -> list[Any]:
  def some(prefix: str, count: int, share: float = 1) -> str | None:
    return f"{prefix}-{rng.randrange(count)}" if count and rng.random() < share else None

  party_names = [*BANK_TEXTS, *(f"Bolag {i} AB" for i in range(parties))]
  rows: dict[str, list[dict[str, Any]]] = {
    "company": rng.choice([[{"name": "Exempelbolaget AB"}], []]),
    "accounts": [{"account_number": a, "account_name": f"Konto {a}"} for a in ACCOUNTS if rng.random() < 0.9],
    "parties": [{"id": f"p-{i}", "display_name": rng.choice(party_names), "kind": rng.choice(["company", "person"])} for i in range(parties)],
    "customers": [{"id": f"c-{i}", "party_id": some("p", parties)} for i in range(min(parties, 8))],
    "suppliers": [{"id": f"s-{i}", "party_id": some("p", parties)} for i in range(min(parties, 8))],
    "invoices": [{"id": f"inv-{i}", "customer_id": some("c", 10)} for i in range(10)],
    "supplier_invoices": [
      {
        "id": f"si-{i}",
        "supplier_id": some("s", 10),
        "registration_journal_entry_id": some("je", entries, 0.8),
        "payment_journal_entry_id": some("je", entries, 0.5),
      }
      for i in range(8)
    ],
    "aliases": [{"alias_key": key, "party_id": some("p", parties)} for key in ["almi företag", "figma"] if parties],
  }
  lines = rows["lines"] = []
  for i in range(entries):
    source_type = rng.choice(["manual", "invoice_created", "invoice_paid", "salary_payment", "bank_transaction"])
    source_id = {"invoice_created": some("inv", 10), "invoice_paid": some("inv", 10, 0.8), "salary_payment": some("run", 3, 0.9)}.get(source_type)
    entry = {"journal_entry_id": f"je-{i}", "entry_date": day(rng, -365, 0), "source_type": source_type, "source_id": source_id}
    amount = rng.choice(AMOUNTS)
    lines += [
      {"account_number": rng.choice(ACCOUNTS), "debit_amount": amount, "credit_amount": 0, **entry},
      {"account_number": rng.choice(["1930", rng.choice(ACCOUNTS)]), "debit_amount": None, "credit_amount": amount, **entry},
    ]
  rows["booked_transactions"] = [
    {
      "id": f"t-{i}",
      "journal_entry_id": some("je", entries + 2, 0.95),
      "original_description": rng.choice([None, *BANK_TEXTS]),
      "description": rng.choice([None, "FIGMA", "Hyra lokal"]),
      "merchant_name": rng.choice([None, None, *BANK_TEXTS]),
      "date": day(rng, -365, 5),
    }
    for i in range(entries)
  ]
  documents = rng.choice([0, 6, 25])
  rows["documents"] = [
    {
      "id": f"d-{i}",
      "file_name": f"fil {i}.pdf",
      "doc_type": rng.choice(DOC_TYPES),
      "created_at": f"{day(rng, -300, 0)}T10:00:00+00:00",
      "journal_entry_id": some("je", entries, 0.6),
    }
    for i in range(documents)
  ]
  rows["agreements"] = [
    {
      "id": f"a-{i}",
      "title": f"Avtal {i}",
      "kind": "loan",
      "status": "active",
      "ends_on": rng.choice([None, "2031-01-31"]),
      "amount": rng.choice([None, *AMOUNTS]),
      "period": rng.choice([None, "monthly"]),
      "principal": rng.choice([None, 500000]),
      "counterparty_party_id": some("p", parties + 1, 0.6),
      "counterparty_name": None,
      "source_document_id": some("d", documents, 0.6),
    }
    for i in range(rng.randint(0, 4))
  ]
  agreements = len(rows["agreements"])
  rows["obligations"] = [
    {
      "id": f"o-{i}",
      "agreement_id": some("a", agreements),
      "kind": "amortisation",
      "due_on": day(rng, -200, 90),
      "amount": rng.choice(AMOUNTS),
      "status": status,
      "transaction_id": some("t", max(entries, 1)) if status == "matched" else None,
      "direction": rng.choice(["in", "out", None]),
    }
    for i in range(agreements * 5)
    for status in [rng.choice(["expected", "matched", "matched", "missed"])]
  ]
  rows["transactions"] = [{"id": t["id"], "journal_entry_id": t["journal_entry_id"]} for t in rows["booked_transactions"]]
  sources = [
    {"accounts": "7000-7399"},
    {"account": "5420"},
    {"accounts": [{"account": "2320", "balance": 1}, "2359", "x", {"account": 7}, None]},
    {"node": "party:p-0"},
    {"node": "merchant:figma"},
    {"node": 5},
  ]
  rows["facts"] = [
    {
      "id": f"f-{i}",
      "predicate": predicate,
      "value_text": value,
      "valid_from": rng.choice([None, "2026-03-04"]),
      "source_document_id": some("d", documents + 1, 0.4),
      "sources": rng.choice([None, [], rng.sample(sources, 3)]),
    }
    for i, (predicate, value) in enumerate(rng.sample(FACTS, rng.randint(0, len(FACTS))))
  ]
  rows["document_links"] = [
    {
      "document_id": some("d", documents),
      "target_kind": kind,
      "party_id": some("p", parties) if kind == "party" else None,
      "agreement_id": some("a", agreements) if kind == "agreement" else None,
      "asset_id": None,
    }
    for _ in range(4 if documents else 0)
    for kind in [rng.choice(["party", "agreement", "asset"])]
  ]
  rows["employees"] = [
    {
      "id": f"e-{i}",
      "first_name": "Anna",
      "last_name": rng.choice(["Exempel", ""]),
      "employment_type": rng.choice(["employee", "company_owner"]),
      "employment_end": rng.choice([None, None, day(rng, -40, 40), today]),
    }
    for i in range(4)
  ]
  rows["run_employees"] = [
    {"salary_run_id": f"run-{run}", "employee_id": f"e-{e}", "gross_salary": rng.choice([None, *AMOUNTS])} for run in range(3) for e in range(3)
  ]
  rows["deadlines"] = [
    {"id": f"dl-{i}", "title": title, "due_date": day(rng, 0, 90), "deadline_type": kind, "tax_deadline_type": tax, "status": "upcoming"}
    for i, (title, kind, tax) in enumerate(rng.sample(DEADLINES, rng.randint(0, len(DEADLINES))))
  ]
  details = [{"rule": "rent", "expected_type": "agreement.rental", "evidence": {"accounts": ["5010", "9999"]}}, {"rule": "loan"}, {}]
  rows["expected"] = [{"id": f"x-{i}", "detail": detail} for i, detail in enumerate(rng.sample(details, rng.randint(0, 3)))]
  refs = ["account:1930", "party:p-0", "agreement:a-0", "authority:skatteverket", "fact:f-0", "person:e-0", "nope"]
  return [today, rows, refs]


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:arkiv_api02_part1_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(20261231)
  graphs = [graph_case(rng, parties=parties, entries=entries) for parties, entries in [(0, 0), (3, 10), (6, 25), (30, 60), (45, 90)] for _ in range(6)]
  # The 31st and the 29th of February: a day the month twelve or one back lacks rolls into the next.
  graphs += [graph_case(rng, parties=6, entries=25, today=today) for today in ("2026-10-31", "2026-03-31", "2028-02-29")]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "predicates", "predicates", [[]])
    record(tmp, "recordFacts", "record_facts", [derive_case(rng, schema)[:3] for schema in SCHEMAS for _ in range(12)])
    record(tmp, "companyFacts", "company_facts", [company_case(rng) for _ in range(120)])
    record(tmp, "proposal", "propose_fact_params", [*(proposal_case(rng) for _ in range(150)), *valid_proposals(rng)])
    record(tmp, "merchant", "merchant", [[raw] for raw in [None, *BANK_TEXTS]])
    record(tmp, "graph", "company_graph", graphs)


if __name__ == "__main__":
  main()
