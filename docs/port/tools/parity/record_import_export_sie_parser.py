"""Record the parity fixture of the SIE parser from Accounted (PLAN 6.2; import_export.api.11).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_sie_parser.py     # writes import_export/sie_parser

| Fixture (under import_export/) | TS                                                             | Python                                           |
| ------------------------------ | -------------------------------------------------------------- | ------------------------------------------------ |
| sie_parser                     | src/lib/import/sie-parser.ts parseSIEFile and validateSIEFile, | api.sie.parser.parse_sie_file and                |
|                                | through the oracle                                             | api.sie.file_validation.validate_sie_file        |

The files are well-formed records with damage strewn in. Their years ended long ago or end in 2099, so the validation does not
depend on today. Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/sie_parser.expected.json.gz"
ORACLE = HERE / "import_export_sie_parser_oracle.ts"

ACCOUNTS = ["1510", "1930", "2440", "2611", "2099", "3001", "5010", "8999", "9999", '"1931"', "193", "ABC"]
AMOUNTS = ["100.00", "-100.00", "100", "-100", "0", "0.005", "1.005", "1234,50", '"-1234,50"', "99.995", "-99.99", "1e3", ".5", "7."]
BAD_AMOUNTS = ["", '""', "abc", "100abc", "Infinity", "1e999", "1 000.00", "1.234,50", "--5"]
DAYS = ["20240101", "20240115", "20240229", "20241231", '"20240630"', "20240230", "2024-01-15", "", "00240115", "2024011", "2024 115", "202a0101"]
TEXTS = ['"Hyra"', '""', '"Ingående balans"', '"Ingående saldo aktiekapital"', '"Med \\"citat\\" och \\\\"', '"F\ufffdrs\ufffdljning"', "Utan", '"öppen', '"a\tb"']
OBJECTS = ["{}", "{}", "{}", '{6 "P1"}', '{1 "K 1" 6 "P2"}', '{"06" "P1"}', "{6}", '{6 "P1" 1}', '{x "P1"}', '{6 ""}', '{10 "A" 2 "B"}', '{6 "a}b"}', "{6 P1", '{{6 "P1"}}', '{ 6 P\\ 1 }']


def _amount(rng: random.Random) -> str:
  return rng.choice(BAD_AMOUNTS) if rng.random() < 0.08 else rng.choice(AMOUNTS)


def _row(rng: random.Random, *fields: str) -> str:
  """The fields with the separators programs use, sometimes cut short."""
  if rng.random() < 0.04:
    fields = fields[: rng.randint(1, len(fields))]
  return rng.choice([" ", " ", " ", " ", "\t", "  \t"]).join(fields)


def _transaction(rng: random.Random, tag: str, account: str, amount: str) -> str:
  tail = rng.choice([[], [], [], [rng.choice(DAYS), rng.choice(TEXTS)], ["20240115", '"Rad"', rng.choice(["3", "2,5", "x"]), '"EL"']])
  objects = [] if rng.random() < 0.05 else [rng.choice(OBJECTS)]
  return _row(rng, tag, account, *objects, amount, *tail)


def _voucher(rng: random.Random) -> list[str]:
  number = rng.choice(['""', "abc", "2x"]) if rng.random() < 0.1 else str(rng.randint(1, 9))
  day = rng.choice(DAYS) if rng.random() < 0.15 else rng.choice(DAYS[:4])
  brace = rng.random() < 0.05
  tail = rng.choice([[], [], ["20240116"], ["20240116", '"EL"'], ["", "x"]])
  head = _row(rng, "#VER", rng.choice(["A", "A", "B", '""', '" A"']), number, day, rng.choice(TEXTS), *tail, *(["{"] if brace else []))
  first, second = rng.sample(ACCOUNTS, 2)
  amount = _amount(rng)
  other = amount[1:] if amount.startswith("-") else f"-{amount}"
  lines = [_transaction(rng, "#TRANS", first, amount), _transaction(rng, "#TRANS", second, other)]
  if rng.random() < 0.2:
    lines.insert(0, _transaction(rng, "#BTRANS", "5010", amount))
    lines.insert(1, _transaction(rng, "#RTRANS", first, rng.choice([amount, "5.00"])))
  if rng.random() < 0.08:
    lines.append(_transaction(rng, "#TRANS", "1930", "0.02"))
  body = lines if brace else ["{", *lines]
  return [head, *body, *([] if rng.random() < 0.04 else ["}"])]


def _header(rng: random.Random) -> list[str]:
  year = rng.choice([["20240101", "20241231"], ["20240101", "20241231"], ["20230701", "20241231"], ["20230101", "20241231"], ["20990101", "20991231"]])
  lines = [
    rng.choice(["#FLAGGA 0", "#FLAGGA 1", "#FLAGGA x", "#flagga 0"]),
    rng.choice(["#SIETYP 4", "#SIETYP 4", "#SIETYP 1", "#SIETYP 7", "#SIETYP", "#SIETYP 4I"]),
    rng.choice(['#PROGRAM "Fortnox" 3.0', "#PROGRAM X"]),
    "#FORMAT PC8",
    rng.choice(["#GEN 20250101", "#GEN 20250231", "#GEN", '#GEN "20250101" "EL"']),
    rng.choice(['#FNAMN "Test \\"AB\\""', '#FNAMN ""', "#FNAMN Åäö"]),
    rng.choice(["#ORGNR 556677-8899", '#ORGNR "5566778899" 1 1']),
    rng.choice(['#ADRESS "Eva" "Gatan 1" "123 45 Orten" "08-1"', '#ADRESS "Eva"', "#ADRESS"]),
    rng.choice(["#VALUTA SEK", "#VALUTA sek", '#VALUTA "EUR"', "#VALUTA"]),
    rng.choice(["#KPTYP BAS2014", "#KPTYP EUBAS97", "#KPTYP NE2007", "#KPTYP eu-bas"]),
    _row(rng, "#RAR", rng.choice(["0", "0", "0", "abc"]), *year),
    rng.choice(["#RAR -1 20230101 20231231", "#RAR -1 20231231 20230101", "#RAR -1 20230101 20230231", "#RAR -2 20210101 20221231"]),
  ]
  return [line for line in lines if rng.random() > 0.08]


def _registers(rng: random.Random) -> list[str]:
  lines = [_row(rng, "#KONTO", account, rng.choice(['"Konto"', '""', "Bank"])) for account in ACCOUNTS if rng.random() < 0.7]
  lines += [_row(rng, "#SRU", "1510", "7251"), _row(rng, "#KTYP", "1930", rng.choice(["T", '"T"']))] if rng.random() < 0.4 else []
  pool = [
    '#DIM 1 "Kostnadsställe"',
    '#DIM "6" "Projekt"',
    '#DIM x "Fel"',
    '#UNDERDIM 2 "Bärare" 1',
    '#UNDERDIM 2 "Bärare"',
    '#OBJEKT 6 "P1" "Projekt 1"',
    '#OBJEKT 6 "P2" ""',
    '#OBJEKT 6 " " "Tom"',
    "#PSALDO 0 202401 3001 {} -5",
    "#KSUMMA",
    "#OKÄND 1",
    "#",
    "skräp",
    "#TRANS 1930 {} 5.00",
  ]
  return lines + rng.sample(pool, rng.randint(0, 5))


def _balances(rng: random.Random) -> list[str]:
  lines: list[str] = []
  for tag in ("#IB", "#UB", "#RES", "#OIB", "#OUB", "#PBUDGET"):
    if rng.random() < 0.5:
      continue
    for _ in range(rng.randint(1, 4)):
      year, account = rng.choice(["0", "0", "0", "-1", "-1", '"0"', "x"]), rng.choice(ACCOUNTS)
      if tag == "#PBUDGET":
        objects = [] if rng.random() < 0.2 else [rng.choice(OBJECTS)]
        lines.append(_row(rng, tag, year, rng.choice(["202401", "202412", "202413", '"202402"']), account, *objects, _amount(rng), *rng.choice([[], ["4"]])))
      elif tag in ("#OIB", "#OUB"):
        lines.append(_row(rng, tag, year, rng.choice(["1510", "1930", "2440", "2611", "3001"]), rng.choice(OBJECTS[3:]), _amount(rng), *rng.choice([[], ["2"]])))
      else:
        lines.append(_row(rng, tag, year, account, _amount(rng), *rng.choice([[], [], ["5"], ["1,5"]])))
  return lines


def _file(rng: random.Random) -> str:
  lines = [*_header(rng), *_registers(rng), *_balances(rng)]
  for _ in range(rng.choices([0, 1, 3, 14], [3, 3, 5, 1])[0]):
    lines += _voucher(rng)
  lines += rng.choice([[], [], ["#IB"], ["#VER"], ["  #VER A 99 20240101", ""]])
  return rng.choice(["\n", "\r\n"]).join(lines)


def main() -> None:
  rng = random.Random(20261228)
  cases = [{"args": [_file(rng), rng.random() < 0.8]} for _ in range(700)]
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "sie_parser.json"
    fixture.write_text(json.dumps({"cases": cases}))
    # A verifikat's day is printed from toISOString there: Accounted ran in UTC.
    env = {**os.environ, "TZ": "UTC"}
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "read", str(fixture), "--out", str(OUT)], check=True, env=env)


if __name__ == "__main__":
  main()
