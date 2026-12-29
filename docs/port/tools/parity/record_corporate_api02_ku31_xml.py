"""Record the corporate.api.02 (part 1) fixtures from Accounted (PLAN §6.2), as record_corporate_api01.py does for part 1.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_corporate_api02_ku31_xml.py  # writes three ku31_*.expected.json.gz

Seeded random files: one field at a time from a list of good and bad values, so most files break no rule or a few."""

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


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = HERE / "corporate_api02_ku31_xml_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), str(oracle), export, str(inputs), "--out", str(OUT / f"ku31_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def with_check(nine: str) -> str:
  doubled = [int(d) * (2 - i % 2) for i, d in enumerate(nine)]
  return f"{nine}{-sum(d - 9 if d > 9 else d for d in doubled) % 10}"


PERSONS = [f"{century}{with_check(nine)}" for century, nine in (("19", "800101123"), ("19", "750615234"), ("20", "010203345"), ("20", "000229111"))]
COORDINATION = [f"{century}{with_check(nine)}" for century, nine in (("19", "900171456"), ("20", "010261001"))]
BAD_IDENTITIES = ["", "198001011230", "198013011234", f"19{with_check('800230123')}", f"19{with_check('010229111')}", f"17{with_check('800101123')}", "1980010112", "x98001011234"]
ORGS = [with_check(nine) for nine in ("556000000", "802000000", "212000000")]
NAMES = ["Anna", "Åsa-Märta", "  Bo  ", "O'Neill & \"Co\" <x>", "x" * 50]
BAD_NAMES = [None, "", "   ", "x" * 51, "𝒳" * 26]
EMAILS = [
  "anna@exempel.se", "förnamn.efternamn@företaget.se", "o'brien@example.co.uk", "a@b.c", "1234@567.89", "a.b.c.d@e.f.g.h", "a_@b_.c_", "a-@b-c.d-e",
  "", "@exempel.se", "anna@", "anna@exempel", ".anna@exempel.se", "anna@exempel.se.", "anna@exempel..se", "anna@exempel.se\n", "anna@@exempel.se", "é@exempel.se", "a@" + "b" * 250 + ".c",
]  # fmt: skip


def common_input(rng: random.Random) -> dict[str, Any]:
  def pick(good: list[Any], bad: list[Any]) -> Any:
    return rng.choice(bad) if rng.random() < 0.08 else rng.choice(good)

  return {
    "income_year": pick([2025, 2026, 2000, 2099], [1999, 2100, 2026.5]),
    "payer_org_number": pick(ORGS, ["", "1234567890", "5560000001", PERSONS[0][2:], "556000-0001"]),
    "payer_name": pick(["Exempel AB", "Ek & Berg <AB>", "x" * 50], ["", " ", "x" * 51]),
    "contact": {
      "name": pick(["Anna Ek", " Åsa "], ["", "x" * 51]),
      "phone": pick(["+46701234567", "0" * 20], ["", "0" * 21]),
      "email": pick(EMAILS[:8], EMAILS[8:]),
    },
    "created_at": "2027-01-10T09:30:00",
    "program_name": pick(["Accounted", "x" * 50], ["", "x" * 51]),
  }


def recipient(rng: random.Random, number: int) -> dict[str, Any]:
  def pick(good: list[Any], bad: list[Any], rate: float = 0.05) -> Any:
    return rng.choice(bad) if rng.random() < rate else rng.choice(good)

  row = {
    "specification_number": pick([number], [0, 1, 1.5, 10_000_000_000]),
    "identity": pick([*PERSONS, *COORDINATION], [*BAD_IDENTITIES, f"16{ORGS[0]}"]),
    "first_name": pick(NAMES, BAD_NAMES),
    "last_name": pick(NAMES, BAD_NAMES),
    "street": pick(["Storgatan 1", " Ö "], BAD_NAMES),
    "postal_code": pick(["11122", "SE-111 22"], [None, "", "1234567890"]),
    "city": pick(["Stockholm", "Åmål "], BAD_NAMES),
    "amount": pick([0, 1, 390, 50_000, 9_999_999_999], [-1, 1.5, 10_000_000_000]),
  }
  if rng.random() < 0.1:
    blank = rng.choice([None, "", " "])
    row |= {"first_name": blank, "last_name": blank}
  return row


def file_input(rng: random.Random) -> dict[str, Any]:
  numbers = rng.sample(range(1, 30), rng.randint(0, 4) or rng.randint(0, 4))
  return {
    **common_input(rng),
    "share_name": rng.choice(["Aktier i Exempel AB", "Aktier i Ek & Berg", "", "x" * 51][: 4 if rng.random() < 0.1 else 2]),
    "famansforetag": rng.random() < 0.5,
    "recipients": [recipient(rng, n) for n in numbers],
  }


def main() -> None:
  rng = random.Random(20261228)
  good = {**common_input(random.Random(1)), "income_year": 2026, "payer_org_number": ORGS[0], "payer_name": "Exempel AB", "program_name": "Accounted"}
  emails = [[{**good, "contact": {"name": "Anna", "phone": "1", "email": email}}] for email in EMAILS]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "file", [[file_input(rng)] for _ in range(400)])
    record(tmp, "common", [*emails, *([common_input(rng)] for _ in range(100))])
    record(tmp, "identity", [[value] for value in [*PERSONS, *COORDINATION, *BAD_IDENTITIES]])


if __name__ == "__main__":
  main()
