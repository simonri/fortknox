"""Record the corporate.api.06 fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_corporate_api06.py     # writes the formation_* and bankid_mark fixtures"""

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
SLUGS = ["verksamt", "bolagsordning", "aktiebok", "bank", "aktieagaravtal", "stiftelseurkund", "styrelseprotokoll", "skatteverket", "nope"]
# Skatteverket's published test numbers, a short form and what is no number at all.
PERSONNUMMER = ["195001182046", "201212121212", "19500118-2046", "500118-2046", "", "abc"]
NAMES = ["Anna Ägare", " Bo Bolagsman ", "Cecilia|Suppleant", "Back\\slash", ""]
ROLES = ["ledamot", "ledamot", "suppleant", "ordforande", "vd"]
REGISTRATION = {"orgNumber": "5595386219", "name": "Testbolaget Nord AB", "date": "2026-12-03"}


def record(tmp: Path, export: str, name: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), "parity:corporate_api06_oracle.ts", export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def party(rng: random.Random, number: int) -> dict[str, Any]:
  shares = rng.choice([0, 1, 125, 250, 333, 500, 12_500])
  if rng.random() < 0.25:
    return {
      "id": f"p{number}",
      "type": "company",
      "name": rng.choice(["Holding AB", ""]),
      "orgNumber": rng.choice(["5595386219", "559538-6219", "", "12"]),
      "signatories": rng.choice([[], ["Test Testsson"], ["Test Testsson", " ", " Eva Ek "]]),
      "shares": shares,
      "controlledBy": rng.choice([[], ["Owner One", "Owner Two"]]),
    }
  return {
    "id": f"p{number}",
    "type": "person",
    "name": rng.choice(NAMES),
    "personnummer": rng.choice(PERSONNUMMER),
    "shares": shares,
    "roles": sorted(set(rng.sample(ROLES, rng.randint(0, 3)))),
  }


def case(rng: random.Random) -> list[Any]:
  answers = {
    "names": rng.choice([["Testbolaget Nord AB", "Nordtest AB"], [" ", " Nord AB "], [], [""]]),
    "description": rng.choice(["konsultverksamhet inom systemutveckling", "handel med kläder. . ", " ", ""]),
    "seat": rng.choice(["Stockholm", ""]),
    "address": rng.choice([{}, {"co": "Ek", "street": "Testgatan 1", "postalCode": "11122", "city": "Stockholm"}, {"city": "Lund"}, {"postalCode": "22222"}]),
    "companyEmail": rng.choice(["", "bolag@example.se"]),
    "contact": rng.choice([{}, {"name": "Test Testsson", "email": "test@example.se", "phone": "+46701234567"}]),
    "capital": {"amount": rng.choice([25_000, 50_000, 100_001, 1_234_567]), "shares": rng.choice([3, 500, 700, 1000, 25_000])},
    "parties": [party(rng, number) for number in range(rng.randint(0, 5))],
    "signatoryRule": rng.choice(["board", "board_or_each", "board_or_two"]),
    "auditor": rng.choice([{}, {"has": True}, {"has": True, "name": "Revisor AB"}]),
    "fiscalYearStartMonth": rng.randint(1, 12),
    "extendFirstYear": rng.random() < 0.5,
    "noticeByEmail": rng.random() < 0.5,
    "bank": rng.choice([None, "seb", "swedbank", "handelsbanken", "nordea", "danske", "lunar", "svea", "other"]),
    "tax": {
      "expectedTurnover": rng.choice([None, 0, 120_000, 120_001, 2_000_000, 50_000_000]),
      "expectedProfit": rng.choice([None, 0, -1500, 150_000]),
      "ownerSalary": rng.choice(["now", "later", "no"]),
      "vatPeriod": rng.choice(["quarter", "month", "year"]),
    },
  }
  today = f"{rng.choice([2026, 2027, 2028])}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
  context: dict[str, Any] = {"today": today}
  if rng.random() < 0.6:
    context["deedDate"] = rng.choice([None, "2026-11-21"])
  if rng.random() < 0.5:
    context["registration"] = rng.choice([None, REGISTRATION, {**REGISTRATION, "name": " ", "date": today}])
  return [answers, context, SLUGS]


def written(rng: random.Random) -> str:
  """What a founder types, special characters included."""
  words = ["Test & Co", "<b>Å</b>", '"Ett"', "två\nrader", "1\u202f000\u00a0kr", "\u22125", "a \u2192 b", "Ägare", "x" * 60, ""]
  return " ".join(rng.sample(words, rng.randint(1, 3))).strip()


def block(rng: random.Random) -> dict[str, Any]:
  def flags(*keys: str) -> dict[str, bool]:
    return {key: rng.random() < 0.5 for key in keys if rng.random() < 0.5}

  kind = rng.choice(["heading", "paragraph", "list", "table", "fields", "signatures"])
  number = rng.randint(1, 4)
  match kind:
    case "heading" | "paragraph":
      return {"kind": kind, "text": written(rng), **(flags("muted", "bold") if kind == "paragraph" else {})}
    case "list":
      return {"kind": kind, "items": [written(rng) for _ in range(number)], **flags("ordered")}
    case "table":
      widths = rng.choice([{}, {"widths": [rng.randint(1, 4) for _ in range(number)]}, {"widths": [1] * (number + 1)}])
      return {"kind": kind, "head": [written(rng) for _ in range(number)], "rows": [[written(rng) for _ in range(number)] for _ in range(2)], **widths}
    case "fields":
      return {"kind": kind, "rows": [{"label": rng.choice(["Namn", "Datum"]), "value": written(rng)} for _ in range(number)]}
  return {"kind": kind, "people": [{"name": written(rng), **rng.choice([{}, {"caption": "Stiftare"}])} for _ in range(number)]}


def document(rng: random.Random, number: int) -> list[Any]:
  optional = {key: text for key in ("subtitle", "footer") if rng.random() < 0.7 and (text := written(rng))}
  return [{"slug": "test", "title": "Bolagsordning för Test & Co AB", "blocks": [block(rng) for _ in range(6)], **optional}, number < 10]


def main() -> None:
  rng = random.Random(20261229)
  amounts = [0, 1, -1500, 25_000, 100 / 3, 0.005, 1.005, 0.004, -0.004, 999.995, 1234.5, -1234.5, 0.05, 33.349, 33.35, 99.95, 1_000_000_000]
  files = random.Random(6)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "documents", "formation_documents", [case(rng) for _ in range(250)])
    record(tmp, "numbers", "formation_numbers", [[n] for n in [*amounts, *(rng.uniform(-1e5, 1e6) for _ in range(150))]])
    record(tmp, "files", "formation_files", [document(files, number) for number in range(120)])
    record(tmp, "bankidMark", "bankid_mark", [[]])


if __name__ == "__main__":
  main()
