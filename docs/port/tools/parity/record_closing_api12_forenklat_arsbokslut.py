"""Record the closing.api.12 (part 1) fixtures from Accounted (PLAN §6.2): the förenklat årsbokslut's account mapping, layout and
statements, and what last year's NE-bilaga hands on.

  docs/port/tools/parity/setup.sh                                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api12_forenklat_arsbokslut.py  # writes the .expected.json.gz files
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

RESULT_ACCOUNTS = "3004 3540 3740 3901 3902 3980 3993 3994 4010 4990 5010 6310 6710 6970 7210 7510 7740 7832 7970 8220 8310 8410 8811 8910".split()
BALANCE_ACCOUNTS = "1010 1110 1220 1229 1350 1385 1410 1480 1510 1630 1650 1790 1810 1910 1930 2067 2068 2070 2120 2350 2420 2440 2450 2480 2510".split()
BALANCE_ACCOUNTS += "2611 2641 2650 2710 2731 2820 2840 2850 2890 2972 2990".split()
# Another form's equity and an avsättning, which the statements leave out and refuse.
EXCLUDED_ACCOUNTS = "2010 2081 2091 2210 2290".split()
ODD_ACCOUNTS = ["193", "19300", "8999", "9010"]


def ore(rng: random.Random, high: int) -> float:
  return round(rng.uniform(0, high), rng.choice([0, 2, 2]))


def side(number: str, balance: float) -> list[object]:
  return [number, balance if balance > 0 else 0, -balance if balance < 0 else 0]


def books(rng: random.Random, high: int) -> dict[str, object]:
  """A year's balances before and after the resultatavslut: closed into 2069 or not, balanced on 1930 or not."""
  result = {
    number: rng.choice([1, 1, 1, -0.2]) * (-1 if number[0] == "3" else 1) * ore(rng, high) for number in rng.sample(RESULT_ACCOUNTS, rng.randint(0, 12))
  }
  balance = {number: rng.choice([1, 1, -0.3]) * (1 if number[0] == "1" else -1) * ore(rng, high) for number in rng.sample(BALANCE_ACCOUNTS, rng.randint(0, 14))}
  if rng.random() < 0.15:
    balance |= {number: -ore(rng, high) for number in rng.sample(EXCLUDED_ACCOUNTS, rng.randint(1, 3))}
  outcome = round(sum(result.values()), 2)
  closing = {"2069": round(outcome + rng.choice([0, 0, 0, 0, 0.01, -250]), 2)}
  if rng.random() < 0.85:
    balance["1930"] = round(balance.get("1930", 0) - sum(balance.values()) - outcome, 2)
  pre = [side(number, round(amount, 2)) for number, amount in {**result, **balance}.items()]
  if rng.random() < 0.1:
    pre.append(side(rng.choice(ODD_ACCOUNTS), ore(rng, high)))
  if rng.random() < 0.2:
    # Never closed in these books, with or without a result carried in on 2069.
    carried = [side("2069", ore(rng, 9000))] if rng.random() < 0.5 else []
    return {"full": [*pre, *carried], "preClosing": pre}
  return {"full": [side(number, round(amount, 2)) for number, amount in {**balance, **closing}.items()], "preClosing": pre}


def statements(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(1000):
    high = rng.choice([500, 90_000, 2_500_000])
    case: dict[str, object] = {
      "current": books(rng, high),
      "previous": books(rng, high) if rng.random() < 0.7 else None,
      "isClosed": rng.random() < 0.8,
      "closingAccount": "2069",
    }
    if case["previous"] is None and rng.random() < 0.3:
      case["previousUnavailable"] = True
    cases.append([case])
  return cases


def carried(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(800):
    previous: dict[str, object] = {"kapitalunderlag": 400_000, "priorYearActualCharged": 61_000}
    if rng.random() < 0.6:
      previous["category"] = rng.choice(["full", "pensioner", "passive"])
    if rng.random() < 0.6:
      previous["expansionsfondExistingBalance"] = ore(rng, 200_000)
    funds = [
      {
        "cohort_year": year,
        "balance": ore(rng, 50_000) + 1,
        "latest_return_year": year + 6,
        "status": rng.choice(["mandatory", "overdue", "optional", "optional"]),
      }
      for year in sorted(rng.sample(range(2012, 2026), rng.randint(0, 12)))
    ]
    rutor = {name: rng.choice([0, rng.randint(1, 90_000)]) for name in ("R34", "R36", "R37", "R43")}
    others = [{"faltkod": code, "label": code, "amount": rng.choice([0, rng.randint(1, 9000)])} for code in ("8011", "8012") if rng.random() < 0.6]
    cases.append([previous, {"pfondFonder": funds, "rutor": rutor, "ovrigaUppgifter": others}, rng.choice([2024, 2025])])
  return cases


def main() -> None:
  recordings: list[tuple[str, str, Callable[[random.Random], list[list[object]]]]] = [
    ("forenklat_arsbokslut_layout", "layout", lambda _: [[]]),
    ("forenklat_arsbokslut_mapping", "mapping", lambda _: [[[str(number) for number in range(990, 10_010)] + ["", "abcd", "19 30", "1930\n"]]]),
    ("forenklat_arsbokslut_statements", "statements", statements),
    ("ne_declaration_carried", "carried", carried),
  ]
  for name, export, cases in recordings:
    with tempfile.TemporaryDirectory() as tmp:
      inputs = Path(tmp) / f"{name}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases(random.Random(f"closing.api.12 {name}"))]}))
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_forenklat_arsbokslut_oracle.ts"), export, str(inputs)]
      subprocess.run([*command, "--out", str(OUT / f"{name}.expected.json.gz")], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
