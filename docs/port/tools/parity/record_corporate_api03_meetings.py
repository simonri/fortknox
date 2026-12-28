"""Record the corporate.api.03 (part 1) fixtures from Accounted (PLAN §6.2), with the seeded cases of record_corporate_api02_minutes.py.

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_corporate_api03_meetings.py    # writes the meetings_*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from record_corporate_api02_minutes import AMOUNTS, AUDITOR_ROLES, BOARD_ROLES, COUNTS, HERE, IDS, KINDS, NAMES, OUT, meeting_kind, payload

DAY = "2027-05-10"
PERIOD = {"id": "44444444-4444-4444-8444-444444444444", "period_start": "2026-01-01", "period_end": "2026-12-31"}
CAPACITIES = ["aktieagare", "ombud", "styrelseledamot", "styrelseledamot", "styrelsesuppleant", "vd", "revisor", "ovrig"]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = "parity:corporate_api03_meetings_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), oracle, export, str(inputs), "--out", str(OUT / f"meetings_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def decisions(rng: random.Random, kinds: list[str], at_most: int) -> list[dict[str, Any]]:
  return [
    {
      "id": f"d{n}",
      "kind": (kind := rng.choice(kinds)),
      "outcome": rng.choice(["bifallen", "bifallen", "bifallen", "avslagen", "bordlagd"]),
      "payload": payload(rng, kind) | ({"okand": 1} if rng.random() < 0.05 else {}),
      "text": rng.choice([None, None, None, " Egen text. ", "x" * 2100]),
    }
    for n in range(rng.randint(0, at_most))
  ]


def roles(rng: random.Random) -> list[dict[str, Any]]:
  return [
    {
      "id": f"r{n}",
      "party_id": IDS[who],
      "role": rng.choice([*BOARD_ROLES, *AUDITOR_ROLES, "vd"]),
      "valid_from": rng.choice([None, "2020-01-10", DAY]),
      "valid_to": rng.choice([None, None, None, "2026-12-31"]),
      "name": NAMES[who],
      "party": rng.choice([None, {"name": NAMES[who]}, {"name": NAMES[who]}]),
      "active": rng.random() < 0.8,
    }
    for n, who in enumerate(rng.choices(range(5), k=rng.randint(0, 6)))
  ]


def meeting(rng: random.Random) -> dict[str, Any]:
  kind, organ = meeting_kind(rng)
  status = rng.choice(["draft", "draft", "held", "signed"])
  holders = [
    {"party_id": who, "name": "x", "kind": "person", "shares": (shares := rng.choice(COUNTS)), "votes": shares * 0.5, "present": True, "proxy_name": None}
    for who in rng.sample(IDS, rng.randint(0, 3))
  ]
  voting_list = {"as_of": DAY, "total_shares": sum(h["shares"] for h in holders), "total_votes": 1, "holders": holders}
  return {
    "id": "m1",
    "kind": kind,
    "organ": organ,
    "status": status,
    "meeting_date": DAY,
    "held_at": None if status == "draft" else rng.choice([f"{DAY}T10:00:00+00:00", "2027-05-12T08:00:00+00:00", "2027-05-09T08:00:00+00:00"]),
    "chair_party_id": rng.choice([None, *IDS]),
    "secretary_party_id": rng.choice([None, *IDS]),
    "adjuster_party_ids": rng.sample(IDS, rng.choice([0, 0, 1, 2])),
    "kallelse_date": rng.choice([None, None, "2027-04-01"]),
    "kallelse_method": rng.choice([None, "e-post"]),
    "fiscal_period_id": rng.choice([None, PERIOD["id"], PERIOD["id"], PERIOD["id"]]),
    "attendees": [
      {"party_id": rng.choice([None, *IDS]), "name": "x", "capacity": rng.choice(CAPACITIES), "present": rng.random() < 0.7} for _ in range(rng.randint(0, 4))
    ],
    "voting_list": voting_list if organ == "bolagsstamma" and rng.random() < 0.9 else {},
  }


def template_input(rng: random.Random) -> dict[str, Any]:
  def person(role: str) -> dict[str, Any]:
    who = rng.randrange(5)
    return {"party_id": IDS[who], "name": NAMES[who], "role": role}

  amounts = {"total": 300_000.5, "carried_forward": -250_000}
  report = {
    "version_id": rng.choice([None, IDS[0]]),
    "resultatdisposition": rng.choice([None, "Vinsten balanseras."]),
    "proposed_dividend": rng.choice(AMOUNTS),
    "amounts": rng.choice([None, amounts]),
  }
  auditors = [
    {**person(rng.choice(AUDITOR_ROLES)), "kind": rng.choice(["person", "company"]), "org_number": rng.choice([None, "5560000001"])}
    for _ in range(rng.choice([0, 0, 1, 2]))
  ]
  discharge = [{"party_id": IDS[n], "name": NAMES[n], "roles": rng.sample(["styrelseledamot", "vd"], rng.randint(1, 2))} for n in range(rng.randint(0, 3))]
  return {
    "fiscal_period": PERIOD,
    "annual_report": rng.choice([None, report, report, report]),
    "board": [person(rng.choice(BOARD_ROLES)) for _ in range(rng.randint(0, 3))],
    "auditors": auditors,
    "discharge": discharge,
    "total_shares": rng.choice([0, 3, 7, *COUNTS]),
  }


def numbered(rng: random.Random) -> list[Any]:
  rows = [
    {"id": f"d{n}", "item_number": rng.randint(1, 6), "kind": rng.choice(["ovrigt", "utdelning"]), "payload": rng.choice([{}, {"topic": "avslutande"}])}
    for n in range(rng.randint(0, 6))
  ]
  return [rows, rng.choice([None, "d0", "d2", "annan"]), rng.choice([None, 1, 2, 3, 99])]


def main() -> None:
  rng = random.Random(20261229)
  election = ["val_styrelse", "val_revisor", "utdelning", "andrad_bolagsordning", *KINDS]
  accounts = ["faststallande_rr_br", "faststallande_rr_br", "resultatdisposition", "resultatdisposition", "utdelning"]
  kinds = [("arsstamma", "bolagsstamma"), ("extra_stamma", "bolagsstamma"), ("styrelsemote", "styrelse")]
  kinds += [("per_capsulam", "bolagsstamma"), ("per_capsulam", "styrelse")]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(
      tmp,
      "rules",
      [
        [meeting(rng), decisions(rng, election, 4), roles(rng), rng.choice([0, 1, 2, 3]), rng.choice(["2027-03-01", DAY]), rng.random() < 0.3]
        for _ in range(500)
      ],
    )
    record(tmp, "per_share", [[total, shares] for total in (0, 100, 1.005, 50_000, 1_234_567.89) for shares in (-1, 0, 1, 3, 7, 1000, 999_999)])
    record(tmp, "arsstamma", [[template_input(rng)] for _ in range(150)])
    record(tmp, "procedural", [list(pair) for pair in kinds])
    record(tmp, "agm", [[{**meeting(rng), **({"kind": "arsstamma", "organ": "bolagsstamma"} if n % 4 else {})}, decisions(rng, accounts, 5)] for n in range(250)])
    record(tmp, "numbering", [numbered(rng) for _ in range(150)])
    record(tmp, "attendees", [[{"roles": roles(rng)}] for _ in range(80)])


if __name__ == "__main__":
  main()
