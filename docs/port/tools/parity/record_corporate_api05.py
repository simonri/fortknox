"""Record the corporate.api.05 (part 2) fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_corporate_api05.py     # writes the commitments_*.expected.json.gz and registers_views"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from record_corporate_api04_registers import document, stored_notes

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/corporate"
TODAYS = ["2026-10-29", "2026-02-28", "2027-12-31", "2028-02-29"]
DAYS = [None, "2025-01-31", "2026-01-01", "2026-06-30", "2026-08-31", "2026-11-15", "2027-02-28", "2028-12-31"]
KINDS = ["rental", "loan", "loan", "customer", "investment", "domain"]
AMOUNTS = [None, 0, 0.004, 100.005, 12500, 1234.5, 999999.99]
SECURITIES = ["foretagsinteckning", "fastighetsinteckning", "aganderattsforbehall", "belanad_fordran", "other_security", "borgen", "other_contingency"]


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:corporate_api05_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def view(rng: random.Random) -> list[Any]:
  (given,) = document(rng)
  held = given["roles"]
  roles = held and {
    "as_of": given["as_of"],
    "signatory_rule": rng.choice([None, "Firman tecknas av styrelsen"]),
    "roles": [
      {
        **role,
        "id": f"r{number}",
        "label_sv": role["role"].capitalize(),
        "source": rng.choice(["person", "registry_tic"]),
        "registered_at": rng.choice([None, "2020-02-01"]),
        "decision_id": None,
        "details": {},
      }
      for number, role in enumerate(held["roles"])
    ],
    "signatory_rules": [
      {"id": "s1", "rule_text": "Firman tecknas av VD", "valid_from": None, "valid_to": None, "active": True, "source": "person", "registered_at": None}
    ],
  }
  # The columns the views answer and the replay never reads.
  links = {"decision_id": None, "document_id": rng.choice([None, "d1"]), "journal_entry_id": None}
  keys = ("candidates", "stored")
  entries = {key: [{**e, **links} for e in value] for key, value in zip(keys, (given["candidates"], stored_notes(rng)), strict=True)}
  return [{**entries, "classes": given["classes"], "parties": given["parties"], "roles": roles, "as_of": given["as_of"]}]


def terms(rng: random.Random) -> dict[str, Any]:
  return {
    "kind": rng.choice(KINDS),
    "title": rng.choice(["Hyresavtal kontor", " Lån Handelsbanken\u00a0"]),
    "status": rng.choice(["active", "active", "ended"]),
    "starts_on": rng.choice(DAYS),
    "ends_on": rng.choice(DAYS),
    "first_due_on": rng.choice([None, None, *DAYS]),
    "notice_months": rng.choice([None, 0, 3, 9]),
    "renewal_terms": rng.choice([None, "", "Förlängs tre år i taget"]),
    "amount": rng.choice(AMOUNTS),
    "currency": rng.choice(["SEK", "EUR"]),
    "period": rng.choice([None, "monthly", "quarterly", "yearly", "one_time"]),
  }


def agreement(rng: random.Random) -> list[Any]:
  row = {
    **terms(rng),
    "id": "a1",
    "origin": "manual",
    "counterparty_party_id": None,
    "counterparty_name": "Banken",
    "principal": rng.choice([None, 500000, 1234.5]),
    "interest_rate": rng.choice([None, 4.25]),
    "document_id": None,
    "source_document_id": None,
    "notes": None,
  }
  obligations = [
    {
      "id": f"o{number}",
      "agreement_id": rng.choice(["a1", "a1", "a2"]),
      "kind": "payment",
      "due_on": f"2026-{month:02d}-{day}",
      "amount": rng.choice([100.5, 200]),
      "currency": "SEK",
      "direction": rng.choice(["out", "in"]),
      "status": rng.choice(["expected", "matched", "missed", "waived"]),
      "amount_is_estimate": False,
      "transaction_id": None,
    }
    for number, (month, day) in enumerate((rng.randint(9, 12), rng.choice([10, 28, 29, 30])) for _ in range(rng.randint(0, 5)))
  ]
  deadlines = [
    {"source_key": f"agreement:{id_}:{key}", "due_date": "2027-01-01", "title": key}
    for id_ in ("a1", "a2")
    for key in ("notice", "end", "maturity")
    if rng.random() < 0.4
  ]
  return [row, obligations, deadlines, "2026-10-29"]


def notes(rng: random.Random) -> list[Any]:
  held = [
    {
      "kind": rng.choice(SECURITIES),
      "amount": rng.choice([0, 0.5, 1.5, 85000.4, "250000.00", 1_234_567.5, "0.10", 1200000]),
      "for_group_company": rng.random() < 0.3,
      "valid_from": rng.choice(DAYS),
      "valid_to": rng.choice([None, None, *DAYS]),
    }
    for _ in range(rng.randint(0, 7))
  ]
  links = [
    {
      "relation": rng.choice(["parent", "parent", "subsidiary", "associate"]),
      "counterparty_name": f" Bolag {number} AB ",
      "counterparty_org_number": rng.choice([None, " ", " 559000-0000"]),
      "counterparty_registered_office": rng.choice([None, "", "Stockholm "]),
      "ownership_percent": rng.choice([None, 0, 40, "40.0000", "60.0000", 100]),
      "valid_from": rng.choice(DAYS),
      "valid_to": rng.choice([None, None, *DAYS]),
    }
    for number in range(rng.randint(0, 4))
  ]
  return [held, links, rng.choice(["2026-12-31", "2026-06-30"])]


def main() -> None:
  rng = random.Random(20261229)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "views", "registers_views", [view(rng) for _ in range(80)])
    record(tmp, "schedule", "commitments_schedule", [[terms(rng), rng.choice(TODAYS)] for _ in range(600)])
    record(tmp, "agreement", "commitments_agreement", [agreement(rng) for _ in range(200)])
    record(tmp, "notes", "commitments_notes", [notes(rng) for _ in range(300)])


if __name__ == "__main__":
  main()
