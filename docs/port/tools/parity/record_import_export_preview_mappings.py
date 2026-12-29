"""Record the parity fixture of the SIE import's mapping decision from Accounted (PLAN 6.2; import_export.api.12).

  docs/port/tools/parity/setup.sh                                             # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_preview_mappings.py  # writes import_export/preview_mappings

| Fixture (under import_export/) | TS                                                      | Python                                       |
| ------------------------------ | ------------------------------------------------------- | -------------------------------------------- |
| preview_mappings               | src/lib/import/sie-preview-mappings.ts, on parsed files, | api.sie.preview_mappings and                 |
|                                | through the oracle                                      | api.sie.used_accounts.only_used_sie_mappings |

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/preview_mappings.expected.json.gz"
ORACLE = HERE / "import_export_preview_mappings_oracle.ts"

BAS = ["1510", "1930", "2440", "2614", "2645", "2999", "3001", "4535", "4598", "5420", "6540"]
ODD = ["0099", "0999", "9000", "9999", "193", "193000", "2640", "2641", "1932", "4599", "6111"]
AMOUNTS = ["0", "0.00", "100", "100", "250.50", "-75", "oläsligt"]


def _voucher(rng: random.Random, number: int) -> list[str]:
  day = f"2026{rng.randint(1, 12):02}{rng.randint(1, 28):02}"
  if rng.random() < 0.3:  # a purchase under reverse charge, its basis on a pair beside the cost
    lines = ["#TRANS 5420 {} 100", "#TRANS 1930 {} -100", "#TRANS 4535 {} 100", f"#TRANS {rng.choice(['4598', '4599'])} {{}} -100"]
    lines += ["#TRANS 2645 {} 25", "#TRANS 2614 {} -25"] if rng.random() < 0.5 else []
  else:
    amount = rng.choice(["0", "100", "99.5"])
    debit, credit = rng.sample([*BAS, *ODD], 2)
    lines = [f"#TRANS {debit} {{}} {amount}", f"#TRANS {credit} {{}} -{amount}"]
    if rng.random() < 0.2:
      lines += [f"#BTRANS {rng.choice(ODD)} {{}} 10", f"#RTRANS {credit} {{}} -{amount}"]
  return [f'#VER A {number} {day} "Verifikat"', "{", *lines, "}"]


def _file(rng: random.Random) -> str:
  numbers = rng.sample([*BAS, *ODD], rng.randint(3, 18))
  lines = ["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20260101 20261231", *(f'#KONTO {number} "Konto {number}"' for number in numbers)]
  for _ in range(rng.randint(0, 5)):
    lines.append(f"{rng.choice(['#IB', '#UB', '#RES'])} {rng.choice(['0', '-1'])} {rng.choice([*BAS, *ODD])} {rng.choice(AMOUNTS)}")
  if rng.random() < 0.3:
    lines.append(f'#OIB 0 {rng.choice(BAS)} {{6 "P1"}} {rng.choice(AMOUNTS)}')
  for number in range(rng.randint(0, 5)):
    lines += _voucher(rng, number + 1)
  return "\n".join(lines)


def _case(rng: random.Random) -> list[Any]:
  pool = [*BAS, *ODD]
  targets = [{"account_number": number, "account_name": f"Mål {number}"} for number in rng.sample(pool, rng.randint(0, 20))]
  stored = [
    {"source_account": source, "source_name": "Sparat", "target_account": rng.choice(pool), "confidence": rng.choice([0.5, 1]), "match_type": "manual"}
    for source in rng.sample(pool, rng.randint(0, 5))
  ]
  return [_file(rng), targets, stored, rng.random() < 0.3]


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "preview_mappings.json"
    fixture.write_text(json.dumps({"cases": [{"args": _case(rng)} for _ in range(600)]}))
    env = {**os.environ, "TZ": "UTC"}
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "decide", str(fixture), "--out", str(OUT)], check=True, env=env)


if __name__ == "__main__":
  main()
