"""Record the import file parsers' parity fixtures from Accounted (PLAN 6.2; import_export.api.02).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_import_export_files.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS                                                       | Python                                              |
| ------------------------------ | -------------------------------------------------------- | --------------------------------------------------- |
| normalize_date                 | bank-file/date-utils.ts#normalizeDate                    | api.sie.bank_file.date_utils.normalize_date         |
| detect_skattekonto_file        | skattekonto-file/parser.ts#detectSkattekontoFile         | api.sie.skattekonto_file.parser                     |
| parse_skattekonto_file         | skattekonto-file/parser.ts#parseSkattekontoFile          | api.sie.skattekonto_file.parser                     |
| parse_suppliers_csv            | import_export_files_oracle.ts#parseSuppliersCsv          | api.sie.suppliers.parser.parse_suppliers_file       |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OUT = ROOT / "services/api/src/api/tests/parity/import_export"


def run(module: str, export: str, cases: list[list[object]], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = OUT / f"{name}.expected.json.gz"
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(out)], check=True, env=dict(os.environ))


def dates() -> list[list[object]]:
  values = ["2026-02-28", "2026-02-29", "2024-02-29", "2026/06/06", "2026/06-06", "20260606", "20261306", "1.2.2026", "31.12.2026", "31/12/2026"]
  values += ["12/31/2026", "1/2/2026", "1.2/2026", "1899-12-31", "2100-12-31", "2101-01-01", "2026-00-10", "2026-01-00", "2026-04-31", " 2026-06-06 "]
  values += ["", " ", "26-06-06", "2026-6-6", "2026-06-06T00:00", "2026-06-06\n", "\ufeff2026-06-06", "\u0662\u0660\u0662\u0666-06-06", "inte-ett-datum"]
  return [args for value in values for args in ([value], [value, "MM/DD/YYYY"])] + [[None]]


HEADERS = ['"Testbolaget AB";"556677-8899";""', '"";"556677-8899"', "Testbolaget AB;5566778899;", '"";"";""', ""]
TEXTS = ["Kostnadsränta", "Intäktsränta", "Inbetalning bokförd 260710", "Debiterad preliminärskatt", "Avdragen skatt juni 2026", "Moms", 'A ""B"" C', ""]
AMOUNTS = ["-10", "24 000", "24\u00a0000", "\u221210", "\u201310", "+600", "1 234,56", "1.234", "-0", "0", "0,005", "1.005,5", "12 kr", "trasigt", "", "1,2,3"]
DAYS = ["2026-06-06", "2026-07-11", "20260712", "2025-12-31", "1/8/2026", "inte-ett-datum", "2026-02-30", ""]
MARKERS = ["Ingående saldo", "Utgående saldo", "Ingaende saldo 2026-01-01", "INGÅENDE SALDO 2025-01-01", "Utgående saldo 2026-08-01"]
MARKERS += ["utgaende saldo 2025-12-31"]
BANK = [
  "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo\n2024-01-15;2024-01-15;12345;SPOTIFY AB;-99,00;12345,67",
  'Datum,Transaktion,Kategori,Belopp,Saldo\n2024-01-15,SPOTIFY AB,,"-99,00","12 345,67"',
  "2024-01-12;Betalning moms Skatteverket;-12000\n2024-01-15;SPOTIFY AB;-99\n2024-01-20;Kortköp ICA;-432\n2024-01-25;Swish Anna;-200",
]
FILENAMES = ["export.csv", "skattekonto.skv", "SKATTEKONTO.SKV", "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv", "kontoutdrag.csv", "skv.csv", ""]


def statement(rng: random.Random) -> str:
  """A statement-like file: quoted or not, with or without its header and saldo rows, each possibly broken."""
  quoted = rng.random() < 0.6
  whole = rng.random() < 0.3
  lines: list[str] = [rng.choice(HEADERS)] if whole or rng.random() < 0.6 else []

  def line(*cells: str) -> str:
    return ";".join(f'"{cell}"' if quoted else cell for cell in cells)

  extra = rng.random() < 0.3
  opening = rng.randrange(-900, 900)
  total = opening
  if whole:
    lines.append(line("", "Ingående saldo 2026-05-03", str(opening)))
  for _ in range(rng.randrange(0, 7)):
    if whole:
      amount = rng.randrange(-90000, 90000)
      total += amount
      lines.append(line(rng.choice(DAYS[:3]), rng.choice(TEXTS[:5]), f"{amount:,}".replace(",", " ")))
    elif rng.random() < 0.3:
      cells = [rng.choice(["", rng.choice(DAYS)]), rng.choice(MARKERS), rng.choice([*AMOUNTS, ""])]
      lines.append(line(*cells, *([rng.choice(AMOUNTS)] if extra else [])))
    else:
      cells = [rng.choice(DAYS[: rng.choice([3, 8])]), rng.choice(TEXTS), rng.choice(AMOUNTS[: rng.choice([4, 16])])]
      lines.append(line(*cells[: rng.choice([2, 3, 3, 3, 3])], *([rng.choice(AMOUNTS)] if extra else [])))
      if rng.random() < 0.15:
        lines.append(lines[-1])
  if whole:
    lines.append(line("", "Utgående saldo 2026-08-01", str(total if rng.random() < 0.7 else total + 5)))
  return rng.choice(["", "\ufeff"]) + rng.choice(["\n", "\r\n"]).join(lines)


SUPPLIER_CELLS = {
  "Namn": ["Acme AB", "Müller GmbH", " Exempel  AB ", ""],
  "Leverantör": ["Acme AB", "Beta AB"],
  "Leverantörsuppgifter": ["Acme AB", "Beta AB"],
  "Leverantörsnummer": ["LEV-001", "12"],
  "Orgnr": ["5560217780", "165560217780", "556021-7780", "DE123", "12", ""],
  "Corporate identity number": ["5560217780", ""],
  "Typ": ["EU", "Företag", "svensk", "Swedish", "non_eu_business", "Utländsk", "utomeu", "Privat", "Leverantör", "AB", ""],
  "E-post": ["info@exempel.example", "inte en adress", "a@b", ""],
  "Epost-kod": ["123 45", "411 01"],
  "Telefon": ["08-123 45", "+49 30 1"],
  "Adress 1": ["Storgatan 1", ""],
  "Address line 2": ["Box 1", ""],
  "Postnr": ["123 45", ""],
  "Ort": ["GÖTEBORG", ""],
  "Land": ["SE", "de", "Sverige", "Norge", "Storbritannien", "UK", "Atlantis", ""],
  "VAT-nummer": ["DE123456789", "SE556021778001", "NO123", "GB1", ""],
  "Bankgiro": ["123-4567", "5402 9685", ""],
  "Plusgiro": ["12 34 56-7", "1.2-3", ""],
  "Bankkonto": ["1234-56 789"],
  "IBAN": ["SE35 5000 0000 0549 1000 0003", "se3550000000054910000003", "NOT-AN-IBAN", ""],
  "BIC": ["esse sess", ""],
  "Betalningsvillkor": ["30 dagar netto", "0", "400", "-5", "direkt", ""],
  "Valuta": ["EUR", " sek ", "XYZ", ""],
  "Anteckning": ["Avtal 12", ""],
}


def suppliers(rng: random.Random) -> str:
  others = rng.sample(sorted(SUPPLIER_CELLS), rng.randrange(1, 12))
  headers = [*([] if rng.random() < 0.15 else ["Namn"]), *(h for h in others if h != "Namn")]
  rows = [[rng.choice(SUPPLIER_CELLS[h]) for h in headers] for _ in range(rng.randrange(0, 5))]
  return "".join(";".join(cells) + "\n" for cells in [headers, *rows])


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(20261226)
  statements = [*(statement(rng) for _ in range(500)), *BANK, ""]
  files: list[list[object]] = [[content, rng.choice(FILENAMES[:1] if i % 2 else FILENAMES)] for i, content in enumerate(statements)]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    run("src/lib/import/bank-file/date-utils.ts", "normalizeDate", dates(), "normalize_date", tmp)
    run("src/lib/import/skattekonto-file/parser.ts", "detectSkattekontoFile", files, "detect_skattekonto_file", tmp)
    run("src/lib/import/skattekonto-file/parser.ts", "parseSkattekontoFile", files, "parse_skattekonto_file", tmp)
    run("parity:import_export_files_oracle.ts", "parseSuppliersCsv", [[suppliers(rng)] for _ in range(400)], "parse_suppliers_csv", tmp)


if __name__ == "__main__":
  main()
