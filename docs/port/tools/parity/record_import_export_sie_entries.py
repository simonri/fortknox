"""Record the parity fixture of what an SIE import books from Accounted (PLAN 6.2; import_export.api.10).

  docs/port/tools/parity/setup.sh                                         # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_sie_entries.py   # writes import_export/sie_entries

| Fixture (under import_export/) | TS                                                              | Python                                       |
| ------------------------------ | --------------------------------------------------------------- | -------------------------------------------- |
| sie_entries                    | src/lib/import/sie-import.ts, its pure half, over parseSIEFile's | api.sie.import_preview, .import_entries and  |
|                                | files, through the oracle                                       | .voucher_preparation                         |

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/sie_entries.expected.json.gz"
ORACLE = HERE / "import_export_sie_entries_oracle.ts"
BALANCE = ["1470", "1510", "1930", "2440", "2611", "2099"]
RESULT = ["3001", "4010", "5010", "8999"]
OPENING_TEXTS = ["Ingående balans", "Ingående saldo aktiekapital", "Startverifikat"]


def _amount(rng: random.Random) -> float:
  return rng.choice([100, 0.01, 1.005, 0.335, 12500.5, round(rng.uniform(1, 9000), 2), round(rng.uniform(1, 90), 3)])


def _line(tag: str, account: str, amount: float, rng: random.Random) -> str:
  objects = rng.choice(["", "", '6 "P1"', '1 "K1" 6 "P2"', '6 "P1"'])
  tail = rng.choice(["", "", ' "" "Radtext"', ' 20250110 "Radtext" 1 "ANNA"'])
  return f"{tag} {account} {{{objects}}} {amount:.3f}{tail}"


def _voucher(series: str, number: str, rng: random.Random) -> list[str]:
  day, text = rng.choice(["20250101", "20250115", "20250630", "20251231"]), rng.choice(["Hyra", "", "Faktura 1"])
  shape = rng.random()
  first, second = rng.sample(BALANCE[:-1] + RESULT[:-1], 2)
  amount = _amount(rng)
  off = rng.choices([0, 0.01, -0.4, 1, 1.01, 250], [80, 5, 5, 3, 3, 4])[0]
  lines = [_line("#TRANS", first, amount, rng), _line("#TRANS", second, off - amount, rng)]
  if shape < 0.08:
    day, text, lines = "20250101", rng.choice(OPENING_TEXTS), [f"#TRANS 1930 {{}} {amount:.2f}", f"#TRANS 2099 {{}} {-amount:.2f}"]
  elif shape < 0.16:
    lines = [_line("#BTRANS", first, amount, rng), _line("#BTRANS", second, -amount, rng)]
  elif shape < 0.22:
    lines = [*lines, _line("#BTRANS", first, amount, rng), _line("#RTRANS", second, -amount, rng), _line("#TRANS", second, -amount, rng)]
  elif shape < 0.27:
    lines = lines[: rng.randint(0, 1)]
  elif shape < 0.31:
    lines = [_line("#TRANS", "9999", amount, rng), _line("#TRANS", second, -amount, rng)]
  elif shape < 0.34:
    lines = [f"#TRANS {account} {{}} 0.00" for account in (first, second)]
  elif shape < 0.42:
    day, text = "20251231", "Årets resultat"
    lines = [f"#TRANS 3001 {{}} {amount:.2f}", f"#TRANS 2099 {{}} {-amount:.2f}"]
  return [f'#VER {series} {number} {day} "{text}"', "{", *lines, "}"]


def _balances(tag: str, year: int, accounts: list[str], rng: random.Random, *, balanced: bool) -> list[str]:
  amounts = [round(rng.choice([-1, 1]) * _amount(rng), 2) for _ in accounts]
  if balanced and amounts:
    amounts[-1] = -sum(amounts[:-1])
  return [f"{tag} {year} {account} {amount:.2f}" for account, amount in zip(accounts, amounts, strict=True)]


def _file(rng: random.Random) -> str:
  lines = ["#FLAGGA 0", "#SIETYP 4", '#FNAMN "Test AB"', "#ORGNR 556677-8899", "#RAR 0 20250101 20251231", "#RAR -1 20240101 20241231"]
  lines += [f'#KONTO {account} "Konto {account}"' for account in (*BALANCE, *RESULT, "9999")]
  if rng.random() < 0.55:
    lines += _balances("#IB", 0, rng.sample([*BALANCE, "9999", "3001"], rng.randint(1, 6)), rng, balanced=rng.random() < 0.6)
    lines += [f'#OIB 0 {rng.choice(BALANCE)} {{6 "P{rng.randint(1, 3)}"}} {_amount(rng):.2f}' for _ in range(rng.randint(0, 3))]
  if rng.random() < 0.6:
    lines += _balances("#UB", -1, rng.sample([*BALANCE, "3001"], rng.randint(1, 5)), rng, balanced=rng.random() < 0.6)
    lines += [f'#OUB -1 {rng.choice(BALANCE)} {{{rng.choice([1, 6])} "P{rng.randint(1, 3)}"}} {_amount(rng):.2f}' for _ in range(rng.randint(0, 3))]
  if rng.random() < 0.7:
    lines += _balances("#UB", 0, rng.sample([*BALANCE, "3001"], rng.randint(1, 5)), rng, balanced=False)
    lines += _balances("#RES", 0, rng.sample([*RESULT, "1930"], rng.randint(1, 4)), rng, balanced=False)
  numbers = {"A": 0, "B": 0, "Ö": 0}
  for _ in range(rng.randint(0, 14)):
    if rng.random() < 0.06:
      lines += _voucher(rng.choice(['""', "A"]), '""', rng)
      continue
    series = rng.choice(list(numbers))
    numbers[series] = max(numbers[series] + rng.choices([1, 2, 5, 0, -2], [80, 8, 6, 4, 2])[0], 1)
    lines += _voucher(series, str(numbers[series]), rng)
  return "\n".join(lines)


def _mapped(rng: random.Random) -> list[tuple[str, str]]:
  moved = {"1510": "1511", "2440": "2650", "3001": "3051", "4010": "1470", "2099": "2098"}
  pairs = [(account, moved.get(account, account) if rng.random() < 0.15 else account) for account in (*BALANCE, *RESULT)]
  return [pair for pair in pairs if rng.random() > 0.03] + [("9999", "")]


def _case(rng: random.Random) -> list[Any]:
  return [_file(rng), _mapped(rng), rng.choice([None, ["6"], ["1", "6"], []]), rng.choice(["2099", "2099", "2010"])]


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "sie_entries.json"
    fixture.write_text(json.dumps({"cases": [{"args": _case(rng)} for _ in range(500)]}))
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "entries", str(fixture), "--out", str(OUT)], check=True)


if __name__ == "__main__":
  main()
