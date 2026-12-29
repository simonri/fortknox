"""Record the parity fixture of the import theater from Accounted (PLAN 6.2; import_export.api.12).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_theater_model.py  # writes import_export/theater_model

| Fixture (under import_export/) | TS                                                              | Python                                      |
| ------------------------------ | --------------------------------------------------------------- | ------------------------------------------- |
| theater_model                  | src/lib/import/theater-model.ts, on parsed files, by the oracle | api.sie.theater_model.build_theater_model   |

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/theater_model.expected.json.gz"
ORACLE = HERE / "import_export_theater_model_oracle.ts"

ACCOUNTS = [str(number) for number in (1510, 1930, 1940, 2440, 2611, 2641, 2710, 3001, 3041, 4010, 5010, 5420, 6110, 6212, 6540, 7010, 8310, 9999)]
MERCHANTS = ["Byggmax", "Ahlsell Sverige", "Telia", "ICA Kvantum", "Åhléns", "Loopia", "Örebro kommun", "OK-Q8", "PAYPAL *SPOTIFY", "ANTHROPIC* CLAUDE", "AB", "Ek"]
FORMS = ["{}", "{} AB", "{} ab", "SWISH {}", "BANKGIRO {}", "{} 20260115", "{} INV-123", "{} mars", "{} JW", "  {}  "]
OWN_TEXTS = ["Lön juli", "LÖNER", "Moms Q2", "Omföring", "Årets resultat", "ÖRESAVRUNDNING", "Rättelse A12", "", "  ", "12345678", "Bokslutsbyrån", "Momsen kom"]


def _voucher(rng: random.Random, number: int, merchants: list[str]) -> list[str]:
  text = rng.choice(OWN_TEXTS) if rng.random() < 0.2 else rng.choice(FORMS).format(rng.choice(merchants))
  lines = [f"#TRANS {rng.choice(ACCOUNTS)} {{}} {rng.choice(['', '-'])}{rng.choice(['0', '100', '100', '80.50', '1250'])}" for _ in range(rng.randint(0, 5))]
  return [f'#VER A {number} 2026{rng.randint(1, 12):02}{rng.randint(1, 28):02} "{text}"', "{", *lines, "}"]


def _file(rng: random.Random) -> str:
  years = [f"#RAR -{index} {2026 - index}0101 {2026 - index}1231" if index else "#RAR 0 20260101 20261231" for index in range(rng.randint(0, 3))]
  rng.shuffle(years)
  lines = ["#FLAGGA 0", "#SIETYP 4", *(['#FNAMN "Nordvik Bygg AB"'] if rng.random() < 0.8 else []), *years]
  lines += [f'#KONTO {number} "Konto {number}"' for number in rng.sample(ACCOUNTS, rng.randint(0, len(ACCOUNTS)))]
  if rng.random() < 0.2:
    lines.append('#KONTO 1930 "Banken igen"')
  merchants = rng.sample(MERCHANTS, rng.randint(1, len(MERCHANTS))) + [f"Leverantör {chr(65 + index)}xx" for index in range(rng.choice([0, 0, 20]))]
  for number in range(rng.choice([0, 3, 15, 80])):
    lines += _voucher(rng, number + 1, merchants)
  return "\n".join(lines)


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "theater_model.json"
    fixture.write_text(json.dumps({"cases": [{"args": [_file(rng)]} for _ in range(300)]}))
    env = {**os.environ, "TZ": "UTC"}
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "theater", str(fixture), "--out", str(OUT)], check=True, env=env)


if __name__ == "__main__":
  main()
