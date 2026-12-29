"""Record the corporate.api.03 (part 2) fixtures from Accounted (PLAN §6.2), on seeded cases.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_corporate_api03_owner_tax.py    # writes the owner_tax_*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from record_corporate_api02_minutes import HERE, OUT

AMOUNTS = [0, 0, 0.005, 1.005, 100_000, 100_000.01, 299_999.99, 644_800, 1_234_567.89, 3_000_000, 9_876_543.215]
PARTIES = ["anna", "bo"]
AS_OF = "2025-12-31"
DAYS = ["2020-01-10", "2022-03-01", "2024-06-01", AS_OF, "2026-02-01"]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = "parity:corporate_api03_owner_tax_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), oracle, export, str(inputs), "--out", str(OUT / f"owner_tax_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def amount(rng: random.Random) -> float:
  return rng.choice([*AMOUNTS, round(rng.uniform(0, 12_000_000), 2)])


def k10(rng: random.Random) -> dict[str, Any]:
  total = rng.choice([0, 3, 7, 500, 1000, 999_999, 2_500_000])

  def figure(source: str) -> dict[str, Any]:
    return {"amount": amount(rng) if rng.random() < 0.97 else -5, "source": source, "detail_sv": f"Från {source}"}

  return {
    "shares_at_start": rng.randint(0, total),
    "total_shares_at_start": total,
    "uses_basic_amount": rng.random() < 0.8,
    "payroll_base": figure("payroll"),
    "own_pay": {**figure("payroll"), "amount": rng.choice([0, 1, 12_345.67, 600_000])},
    "cost_basis": figure("register"),
    "saved_dividend_space": figure("owner"),
    "dividend": {**figure("ledger"), "amount": amount(rng) * rng.choice([1, 1, 2])},
  }


def cost_basis(rng: random.Random) -> list[Any]:
  events = []
  for number in range(1, rng.randint(2, 7)):
    start = rng.randint(1, 900)
    kind = rng.choice(["bildande", "nyemission", "fondemission", "overlatelse", "overlatelse", "overlatelse", "aktiebrev", "ingaende", "split"])
    rangeless = kind == "split" and rng.random() < 0.7
    events.append(
      {
        "id": f"e{number}",
        "event_number": number if rng.random() < 0.95 else 0,
        "event_date": rng.choice(DAYS),
        "kind": kind,
        "to_party_id": rng.choice([*PARTIES, *PARTIES, None]),
        "range_start": None if rangeless else start,
        "range_end": None if rangeless else start + rng.randint(0, 500),
        "transfer_reason": rng.choice(["kop", "kop", "gava", "arv", None]) if kind == "overlatelse" else None,
        "price_total": rng.choice([None, 0, 25_000, 25_000, 100_000.01, 333.33]),
        "corrects_event_id": None,
      }
    )
  if rng.random() < 0.25:
    voided = {"id": "r", "event_number": 9, "event_date": rng.choice(DAYS), "kind": "rattelse", "corrects_event_id": "e1"}
    events.append({**voided, "to_party_id": None, "range_start": None, "range_end": None, "transfer_reason": None, "price_total": None})
  first = rng.randint(1, 400)
  held = [{"range_start": first, "range_end": first + rng.randint(0, 300)}, {"range_start": 900, "range_end": 1000}][: rng.randint(0, 2)]
  contributions = [
    {
      "party_id": rng.choice(PARTIES),
      "kind": rng.choice(["contribution", "contribution", "repayment"]),
      "conditional": rng.random() < 0.3,
      "status": rng.choice(["booked", "booked", "registered", "cancelled"]),
      "promised_on": rng.choice(DAYS),
      "amount": rng.choice([0.1, 0.2, 40_000, 1_005.55]),
    }
    for _ in range(rng.randint(0, 5))
  ]
  return [rng.choice(PARTIES), held, events, AS_OF, contributions]


def loans(rng: random.Random) -> list[Any]:
  return [
    AS_OF,
    [
      {
        "kind": rng.choice(["loan", "loan", "security"]),
        "amount": rng.choice([0, 0.4, 0.5, 1234.5, 50_000, 1_250_000.005]),
        "interest_rate": rng.choice([None, 0, 4.5, 2.555, 5]),
        "terms": rng.choice([None, "", " ", "Amortering  1 000 kr\n per månad. ", "Betalas vid anfordran..", "Borgen"]),
        "category": rng.choice(["board", "ceo"]),
      }
      for _ in range(rng.randint(0, 5))
    ],
  ]


def titles() -> Iterable[list[Any]]:
  for kind, organ in [("arsstamma", "bolagsstamma"), ("extra_stamma", "bolagsstamma"), ("styrelsemote", "styrelse")]:
    yield from ([{"kind": kind, "organ": organ, "sequence_number": n, "meeting_date": "2026-05-10"}] for n in (None, 0, 3))
  for organ in ("bolagsstamma", "styrelse"):
    yield from ([{"kind": "per_capsulam", "organ": organ, "sequence_number": n, "meeting_date": "2026-05-10"}] for n in (None, 0, 3))


def main() -> None:
  rng = random.Random(20261230)
  names = ["", "  ", "Anna  Ek", " anna ek ", "ÅSA Öberg", "A\u030asa O\u0308berg", "Bo\u00a0Ek", "BO\tEK\n", "José", "STRASSE Straße"]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "k10", [[k10(rng)] for _ in range(400)])
    record(tmp, "cost_basis", [cost_basis(rng) for _ in range(400)])
    record(tmp, "board_note", [loans(rng) for _ in range(150)])
    record(tmp, "title", titles())
    record(tmp, "name_key", [[name] for name in names])
    record(tmp, "vocabulary", [[]])


if __name__ == "__main__":
  main()
