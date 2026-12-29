"""Record the corporate.api.01 (part 2) fixtures from Accounted (PLAN §6.2), as record_corporate_api01.py does for part 1.

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_corporate_api01_capital.py  # writes six capital_*.expected.json.gz

Seeded random registers and amounts around the half öre, where the doubles of the TS and exact decimals part ways."""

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

AMOUNTS = [0, 0.004, 0.005, 0.01, 0.1, 1, 1.005, 2.675, 10.075, 33.335, 100, 1234.565, 12345.67, 99_999.995, 1_000_000, 9_999_999.99]


def record(tmp: Path, export: str, cases: Iterable[list[Any]], name: str) -> None:
  inputs = tmp / f"{name}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = HERE / "corporate_api01_capital_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), str(oracle), export, str(inputs), "--out", str(OUT / f"capital_{name}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def split_cases(rng: random.Random) -> list[list[Any]]:
  cases = []
  for _ in range(400):
    holders = []
    for i in rng.sample(range(50), rng.randint(0, 8)):
      by_class = [{"share_class_id": c, "code": c, "shares": rng.choice([0, 1, 2, 3, 7, 50, 333, 1000, 12_345])} for c in rng.sample("AB", rng.randint(1, 2))]
      holders.append({"party_id": f"p{i:02}", "by_class": by_class})
    per_share = {"kind": "per_share", "amount_per_share": rng.choice([*AMOUNTS, round(rng.uniform(0, 50), 3)])}
    total = {"kind": "total", "total": rng.choice([*AMOUNTS, round(rng.uniform(0, 100_000), 2)])}
    cases.append([holders, rng.choice([per_share, total]), rng.choice([None, [], ["A"], ["B"], ["A", "B"], ["C"]])])
  return cases


def famans_cases(rng: random.Random) -> list[list[Any]]:
  return [[[{"party_id": f"p{i}", "votes": rng.choice([0, 1, 10, 25, 333, 1000])} for i in range(rng.randint(0, 9))]] for _ in range(100)]


def line_cases() -> list[list[Any]]:
  cases: list[list[Any]] = []
  for a in AMOUNTS:
    cases += [
      ["dividendDecisionLines", ["2098", a]],
      ["dividendPayoutLines", ["1940", a]],
      ["contributionLines", ["1685", a, True]],
      ["contributionLines", ["1930", a, False]],
      ["contributionRepaymentLines", ["1930", a]],
      ["nyemissionRegistrationLines", [a]],
      ["fondemissionLines", ["2097", a]],
      ["minskningLines", ["2890", a]],
      *(["nyemissionPaymentLines", ["1930", a, premium]] for premium in AMOUNTS),
    ]
  return cases


def propose_cases(rng: random.Random) -> list[list[Any]]:
  parties = {"p0": {"name": "Anna", "kind": "person"}, "p1": {"name": "Bo AB", "kind": "company"}, "p2": {"name": "Cia", "kind": "person"}}
  cases = []
  for _ in range(100):
    votes = [rng.choice([0, 1, 25, 26, 50, 75, 100]) for _ in range(rng.randint(0, 5))]
    holders = [{"party_id": f"p{i}", "votes": v, "votes_pct": rng.choice([v, v + 0.25, 33.33]), "capital_pct": rng.choice([0, 12.5, 100])} for i, v in enumerate(votes)]
    cases.append([{"total_votes": sum(votes), "holders": holders}, parties])
  return cases


def reconcile_cases() -> list[list[Any]]:
  shares, capital = [0, 3, 700, 1000], [None, 0, 25_000, 50_000, 100_000.5]
  return [[n, {"aktiekapital": c, "antal_aktier": s}] for n in shares for c in capital for s in [None, *shares]]


def snapshot_cases() -> list[list[Any]]:
  positions = [
    "Verkställande direktör", "Verkstallande direktor", "Extern VD", "VD", "Vice VD", "Vice verkställande direktör", "Deputy CEO", "ceo", "externalCeo", "Styrelseordförande",
    "Chairman of the board", "Styrelsesuppleant", "Suppleant", "deputyBoardMember", "Huvudansvarig revisor", "principalAuditor", "Revisorssuppleant", "Lekmannarevisor", "Revisor", "auditor",
    "Extern firmatecknare", "Styrelseledamot", "Ledamot", "Ledamot av råd", "boardMember", "Bolagsman", "", "  VD  ", None, 7,
  ]  # fmt: skip
  people: list[Any] = [{"name": "Anna Ek", "positionDescription": p, "positionStart": "2020-01-10T00:00:00", "positionEnd": "2020"} for p in positions]
  people += [{"name": f"P{i}", "positionType": p, "positionStart": 3} for i, p in enumerate(positions)]
  people += [{"roleByPersonName": " Bo Ek ", "positionType": "ceo"}, {"roleByCompanyName": "Byrån", "positionType": "auditor"}, {"name": "ANNA EK", "positionType": "ceo"}]
  people += [{"name": n, "positionType": "auditor"} for n in ("Revision AB", "Revision Handelsbolag", "Absalon", "  ")]
  signatory: list[Any] = [
    {"description": d}
    for d in ("> Firman tecknas av styrelsen > Firman tecknas av VD", " Firman tecknas\n av  styrelsen ", "Dessutom har VD rätt. Firman tecknas av två", ">", "", None, 4)
  ]
  whole = {"representatives": [*people, "garbage", None, []], "signatory": [*signatory, None, "x"]}
  one_by_one = [[{"representatives": [p]}] for p in people]
  return [[whole], *one_by_one, *([v] for v in (None, "x", {}, [], {"representatives": [], "signatory": {}}, {"representatives": {}}))]


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "splitDividend", split_cases(rng), "split")
    record(tmp, "deriveFamansforetag", famans_cases(rng), "famans")
    record(tmp, "lines", line_cases(), "lines")
    record(tmp, "propose", propose_cases(rng), "propose")
    record(tmp, "reconcileWithSettings", reconcile_cases(), "reconcile")
    record(tmp, "snapshot", snapshot_cases(), "snapshot")


if __name__ == "__main__":
  main()
