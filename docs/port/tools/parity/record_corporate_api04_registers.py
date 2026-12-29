"""Record the corporate.api.04 (part 2) fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_corporate_api04_registers.py    # writes the registers_*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/corporate"
DAYS = ["2020-01-10", "2021-03-01", "2022-06-30", "2024-01-01"]
PARTIES = ["anna", "bo", "cia", "holding"]
KINDS = ["nyemission", "overlatelse", "overlatelse", "indragning", "omvandling", "split", "sammanlaggning", "aktiebrev", "aktiebrev", "pant", "nyttjanderatt"]
FIELDS = ["share_class_id", "to_share_class_id", "from_party_id", "to_party_id", "range_start", "range_end", "transfer_reason", "price_total", "ratio"]
FIELDS += ["aktiebrev_number", "aktiebrev_action", "counterparty_party_id", "note_status", "corrects_event_id", "registered_on", "note"]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = "parity:corporate_api04_registers_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), oracle, export, str(inputs), "--out", str(OUT / f"registers_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def share_classes(rng: random.Random) -> list[dict[str, Any]]:
  keys = ["samtycke", "forkop", "hembud", "omvandling", "inlosen"]
  return [
    {
      "id": code,
      "code": code,
      "name": rng.choice([None, "Stamaktier"]),
      "votes_per_share": rng.choice([1, 10, 0.5, 0.25, 0]),
      **{f"forbehall_{key}": rng.random() < 0.3 for key in keys},
      "forbehall_text": rng.choice([None, "Hembud enligt § 9 & <10>"]),
      "bolagsordning_reference": rng.choice([None, "§ 9"]),
    }
    for code in ("A", "B")
  ]


def entry(rng: random.Random, number: int, kind: str, earlier: list[str]) -> dict[str, Any]:
  size, unit = rng.choice([(40, 10), (40, 10), (2_000, 10), (10, 1)])
  start = rng.randrange(0, size, unit) + 1
  # Nobody holds more than a transfer names: most histories start with the whole register in few hands.
  span = {"range_start": start, "range_end": rng.randrange(start + unit - 1, size + unit, unit)}
  event: dict[str, Any] = {
    **dict.fromkeys(FIELDS),
    "id": f"e{number}",
    "event_number": number if rng.random() < 0.95 else 0,
    "event_date": rng.choice(DAYS),
    "occurred_on": rng.choice([None, None, "2019-12-31"]),
    "kind": kind,
    "created_at": "2026-02-01T10:00:00Z",
    "note": rng.choice([None, None, "Enligt avtal. "]),
    "price_total": rng.choice([None, 25_000, 1_234.5]),
    "registered_on": rng.choice([None, "2024-02-02"]),
  }
  held = {**span, "share_class_id": rng.choice("AAB"), "from_party_id": rng.choice(PARTIES)}
  match kind:
    case "bildande" | "ingaende" | "fondemission":
      return {**event, **span, "share_class_id": rng.choice("AAB"), "to_party_id": rng.choice(PARTIES)}
    case "nyemission":
      first = rng.choice([41, 61, 81, 2_001])
      issue = {"range_start": first, "range_end": first + 19, "share_class_id": rng.choice("AB"), "to_party_id": rng.choice(PARTIES)}
      return {**event, **issue}
    case "overlatelse":
      return {**event, **held, "to_party_id": rng.choice(PARTIES), "transfer_reason": rng.choice([None, "kop", "gava", "arv"])}
    case "indragning":
      return {**event, **held}
    case "omvandling":
      return {**event, **held, "to_share_class_id": rng.choice("AB")}
    case "split" | "sammanlaggning":
      return {**event, "ratio": rng.choice([2, 5, 10])}
    case "aktiebrev":
      return {**event, **span, "aktiebrev_number": rng.choice(["1", "2", "3"]), "aktiebrev_action": rng.choice(["issued", "issued", "returned"])}
    case "pant" | "nyttjanderatt":
      return {**event, **span, "counterparty_party_id": rng.choice([*PARTIES, "gone"]), "note_status": rng.choice(["open", "open", "closed"])}
    case "rattelse":
      return {**event, "corrects_event_id": rng.choice([*earlier, "nope"]), "note": "Fel dag"}
  return event


def candidates(rng: random.Random) -> list[dict[str, Any]]:
  founded = {"range_start": 1, "range_end": rng.choice([40, 40, 2_000]), "event_date": DAYS[0], "event_number": 1, "share_class_id": "A"}
  events = [{**entry(rng, 1, rng.choice(["bildande", "ingaende"]), []), **founded}]
  for number in range(2, rng.randint(5, 30)):
    kind = rng.choices([rng.choice(KINDS), "rattelse", "anteckning", "fondemission"], [16, 2, 1, 1])[0]
    events.append(entry(rng, number, kind, [e["id"] for e in events]))
  return events


def stored_notes(rng: random.Random) -> list[dict[str, Any]]:
  return [entry(rng, number, rng.choice(["aktiebrev", "pant", "nyttjanderatt"]), []) for number in range(40, 40 + rng.randint(0, 4))]


def party(rng: random.Random, party_id: str) -> dict[str, Any]:
  is_company = party_id == "holding"
  address = {
    "line1": rng.choice([None, "Storgatan 1"]),
    "line2": rng.choice([None, " ", "c/o Ek"]),
    "postal_code": rng.choice([None, "111 22"]),
    "city": rng.choice([None, "Stockholm"]),
    "country": rng.choice([None, "SE", "NO"]),
  }
  return {
    "party_id": party_id,
    "name": {"anna": "Anna Ek", "bo": "Bo <Åberg>", "cia": "Cia & Ek", "holding": "Holding AB"}[party_id],
    "kind": "company" if is_company else "person",
    "org_number": rng.choice([None, "5560000001"]) if is_company else None,
    "personnummer_masked": None if is_company else rng.choice([None, "XXXXXXXX-1234"]),
    "foreign_id_masked": rng.choice([None, "XXXXX4321"]),
    "birth_date": rng.choice([None, "1980-01-01"]),
    "address": rng.choice([None, address]),
    "email": None,
  }


def document(rng: random.Random) -> list[Any]:
  parties = [party(rng, party_id) for party_id in PARTIES]
  held_roles = ["styrelseordforande", "styrelseledamot", "styrelsesuppleant", "vd", "revisor"]
  roles = [
    {
      "party_id": person["party_id"],
      "role": role,
      "valid_from": rng.choice([None, "2020-01-10", "2023-01-01"]),
      "valid_to": rng.choice([None, "2022-12-31"]),
      "active": rng.random() < 0.7,
      "party": rng.choice([person, person, None]),
    }
    for person in parties
    for role in rng.sample(held_roles, rng.choice([0, 1, 2]))
  ]
  return [
    {
      "candidates": [{**e, "event_number": number} for number, e in enumerate(candidates(rng), 1)],
      "classes": share_classes(rng),
      "parties": parties,
      "roles": rng.choice([None, {"roles": roles}, {"roles": roles}]),
      "company": rng.choice([{"name": "Exempel AB", "org_number": "5560000001"}, {"name": "Ek & Berg AB (publ)", "org_number": None}]),
      "full": rng.choice([None, {}, {"anna": "19800101-1234", "bo": "DE123456789"}]),
      "as_of": "2026-10-29",
      "generated_at": "2026-10-30",
    }
  ]


def names(rng: random.Random) -> Iterable[list[Any]]:
  register = ["Lindqvist, Karl Erik", "Berg Holm, Nils Olof", "Sjöberg, Maja Linnea", "Ek, Anna", "Ek, Anna Anna", "anna ek", "Karl", "ÅKE  ÖST"]
  typed = ["Karl Erik Lindqvist", "Karl Lindqvist", "Olof Holm", "karl", "ANNA EK", "Ek Anna", "Anna Anna Ek", "Åke Öst", " ", "", "Maja\u00a0Sjöberg"]
  typed += ["Bo AB (publ)", "Publikt Bolag AB", "Republikt AB", "Bolaget publikt", "AB12", "DE 12345"]
  for name in typed:
    yield [register, name]
    for _ in range(6):
      yield [rng.sample(register, rng.randint(1, 6)), name]


def main() -> None:
  rng = random.Random(20261229)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "replay", [[candidates(rng), stored_notes(rng), share_classes(rng), rng.choice(DAYS)] for _ in range(400)])
    record(tmp, "documents", [document(rng) for _ in range(60)])
    record(tmp, "names", names(rng))


if __name__ == "__main__":
  main()
