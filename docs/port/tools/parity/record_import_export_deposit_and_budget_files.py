"""Record the BG Max, camt.054, budget file and stated opening balance parity fixtures from Accounted (PLAN 6.2; import_export.api.19).

  docs/port/tools/parity/setup.sh                                                      # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_deposit_and_budget_files.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (src/lib/import/)                                             | Python                                       |
| ------------------------------ | ---------------------------------------------------------------- | -------------------------------------------- |
| parse_bg_max                   | bgmax/parser.ts parseBgMax                                       | api.sie.bgmax.parser.parse_bg_max            |
| parse_camt054                  | camt054/parser.ts parseCamt054                                   | api.sie.camt054.parser.parse_camt054         |
| sie_file_opening_balance       | opening-balance/sie-file.ts toSIEFileOpeningBalance              | api.sie.opening_balance.sie_file             |
| budget_file                    | budget/read-file.ts, then import-budget.ts planBudgetImport, by  | api.sie.budget_file, api.sie.budget_import   |
|                                | the oracle                                                       |                                              |

Deterministic: a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"

GIROS = ["9990128", "5550444", "8880348", "1234567", "0", "12", "9912346"]
NAMES = ["Kund AB", "Bolaget i Norr", "  Åse   Öberg ", "", "O'Brien & Co"]
REFERENCES = ["10017", "Faktura 1002", "", "  9999  ", "RF18 5390 0754 7034", "Hyra\u00a0maj"]


def _record(tk: str, *fields: tuple[int, str]) -> str:
  line = tk.ljust(80)
  for start, value in fields:
    line = line[: start - 1] + value + line[start - 1 + len(value) :]
  return line


def _payment(rng: random.Random, tk: str, ore: int) -> list[str]:
  reference = rng.choice(REFERENCES)
  amount = f"{ore:018}" if rng.random() < 0.98 else rng.choice(["", "12 34", "ABC"]).ljust(18)
  serial = f"{rng.choice([0, 1, 101, 999999]):012}"
  payer = rng.choice(GIROS).zfill(10)
  lines = [_record(tk, (3, payer), (13, rng.choice([reference.rjust(25), reference.ljust(25)])), (38, amount), (56, rng.choice("012345 ")), (58, serial))]
  for _ in range(rng.choice([0, 0, 1, 2])):
    lines.append(_record(rng.choice(["22", "23"]), (13, rng.choice(REFERENCES).rjust(25))))
  if rng.random() < 0.3:
    lines += [_record("25", (3, rng.choice(["Tack för leveransen", "rad  två", ""]))) for _ in range(rng.randint(1, 3))]
  if rng.random() < 0.6:
    lines.append(_record("26", (3, rng.choice(NAMES)), (38, rng.choice(["AB", "", " HB "]))))
  if rng.random() < 0.3:
    lines += [_record("27", (3, "Storgatan 1"), (38, "90325")), _record("28", (3, "UMEÅ"))]
  if rng.random() < 0.4:
    lines.append(_record("29", (3, rng.choice(["005560160680", "195001011234", "000000000000", "5560160680", ""]))))
  return lines


def _bg_max(rng: random.Random) -> list[str]:
  lines = [_record("01", (3, "BGMAX" if rng.random() < 0.97 else "BGMIN"), (45, "T" if rng.random() < 0.05 else "P"))] if rng.random() < 0.97 else []
  counts = [0, 0, 0, 0]
  for section in range(rng.randint(0, 4)):
    if rng.random() < 0.97:
      lines.append(_record("05", (3, rng.choice(GIROS).zfill(10)), (23, rng.choice(["SEK", "EUR", "sek", "   "]))))
    total = payments = 0
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
      tk, ore = rng.choice(["20", "20", "20", "21"]), rng.choice([10000, 25050, 1, 0, 99999999, 5])
      lines += _payment(rng, tk, ore)
      total += ore if tk == "20" else -ore
      payments += 1
      counts[0 if tk == "20" else 1] += 1
    if rng.random() < 0.05:
      lines.append(_record("99", (3, "NYTT")))
    if rng.random() < 0.95:
      declared = total if rng.random() < 0.95 else total + 1
      day = rng.choice(["20260914", "20260915", "20260930", "20240229"]) if rng.random() < 0.95 else rng.choice(["20260230", "20261301", "2026091", "ABCDEFGH"])
      account = rng.choice(["84800000123456", "", "5000 1234567"]).zfill(35)
      amount = f"{max(declared, 0):018}" if rng.random() < 0.97 else " " * 18
      count = f"{payments if rng.random() < 0.95 else payments + 1:08}"
      lines.append(
        _record(
          "15", (3, account), (38, day), (46, rng.choice([f"{section + 1:05}", "     ", "A0001"])), (51, amount), (69, rng.choice(["SEK", "   "])), (72, count)
        )
      )
      counts[3] += 1
  counts[2] = sum(line[:2] in ("22", "23") for line in lines)
  if rng.random() < 0.95:
    if rng.random() < 0.1:
      counts[rng.randrange(4)] += 1
    lines.append(_record("70", *((3 + 8 * at, f"{count:08}") for at, count in enumerate(counts))))
  if rng.random() < 0.3:
    lines = [line.rstrip() for line in lines]
  if rng.random() < 0.2:
    lines.insert(rng.randint(0, len(lines)), "")
  return ["\ufeff" * (rng.random() < 0.1) + rng.choice(["\n", "\r\n"]).join(lines)]


YEAR = [f"2027-{month:02}" for month in range(1, 13)]
BROKEN_YEAR = [f"2026-{month:02}" for month in range(7, 13)] + [f"2027-{month:02}" for month in range(1, 7)]
ACCOUNTS = ["3010", "3041", "3999", "4010", "5010", "7010", "8310", "1930", "2440", "3011", "0099", "9010"]
CHART = [{"account_number": number, "account_name": f"Konto {number}"} for number in ("1930", "2440", "3010", "3011", "3041", "4010", "5010", "7010", "8310")]
MONTHS = [
  "2027-01",
  "202702",
  "2027/3",
  "2027-04-01",
  "jan",
  "Januari 2027",
  "Mar-2027",
  "maj",
  "okt.",
  "2026-12",
  "2027-13",
  "sept",
  "",
  "Totalt",
  46388,
  46419,
  202705,
  2027,
  "2027 6",
  "20271",
]
SHEET_AMOUNTS = [1000, -500, 0, 12.345, 1.005, "1 000,50", "-12 500", "100 000,00", "tusen", "", "0", "1.234", "12,000", "\u2212 45", "200 kr", " "]
DIMS = ["6", "1", "dim 6", "Dimension 1", "", "07", "x", "20"]
CODES = ["H1", "H2", "K1", "H9", ""]


def _month(rng: random.Random) -> Any:
  return rng.choice(MONTHS) if rng.random() < 0.3 else rng.choice(YEAR)


def _sheet(rng: random.Random) -> list[list[Any]]:
  tags = rng.choice([[], ["Dim", "Kod"], ["Kod"], ["Projekt"], ["Kostnadsställe"], ["Projekt", "Kst"], ["Resultatenhet"]])
  names = rng.choice([[], ["Kontonamn"], ["Benämning"], ["Namn"]])
  account = rng.choice(["Konto", "Kontonr", "Kontonummer", "KONTO:", "Account number", "Konto nr", "BAS konto"]) if rng.random() < 0.97 else "Datum"
  if rng.random() < 0.5:
    amounts: list[Any] = [rng.choice(["Månad", "Period", "månad"]), rng.choice(["Belopp", "Budget", "Summa", "Belopp SEK"])]
    if rng.random() < 0.05:
      amounts.pop()
  else:
    heads = rng.choice([YEAR, ["jan", "feb", "mar", "apr", "maj"], [46388, 46419, 46447], ["2027-07", "202708", "sept 2027"]])
    amounts = [*heads[: rng.randint(1, len(heads))], *(["Totalt"] if rng.random() < 0.5 else [])]
  header = [account, *names, *amounts, *tags]
  if rng.random() < 0.4:
    rng.shuffle(header)
  rows: list[list[Any]] = [["Budget 2027"]] if rng.random() < 0.3 else []
  rows.append(header)
  for _ in range(rng.randint(0, 8)):
    number = rng.choice(ACCOUNTS)
    cells: list[Any] = []
    for head in header:
      if head == account:
        cells.append(rng.choice([number, number, int(number), f"{number} Försäljning", f" {number}", "Summa", "", "30100"]))
      elif head in names:
        cells.append(rng.choice(["Försäljning", "", "Hyra"]))
      elif head in tags:
        cells.append(rng.choice(DIMS) if head == "Dim" else rng.choice(CODES))
      elif str(head).lower() in ("månad", "period"):
        cells.append(_month(rng))
      else:
        cells.append(rng.choice(SHEET_AMOUNTS))
    rows.append(cells if rng.random() < 0.95 else cells[: rng.randint(1, len(cells))])
  # A row cut before its dim column stops Accounted; its reader never cuts one.
  dim = header.index("Dim") if "Dim" in header else -1
  return [row if row is header or len(row) == 1 or len(row) > dim else row + [""] * (dim + 1 - len(row)) for row in rows]


def _sie(rng: random.Random) -> str:
  lines = ["#SIETYP 4", "#RAR 0 20270101 20271231", *(["#RAR -1 20260101 20261231"] if rng.random() < 0.5 else [])]
  lines += [f'#KONTO {number} "Konto {number}"' for number in ACCOUNTS if rng.random() < 0.5]
  for _ in range(rng.choice([0, 2, 5, 12])):
    year = rng.choice(["2027", "2027", "2027", "2026"])
    month = f"{year}{rng.randint(1, 12):02}" if rng.random() < 0.95 else rng.choice(["2027", "202713", ""])
    tag = rng.choice(["{}", "{}", '{6 "H1"}', '{1 "K1" 6 "H2"}', '{6 "H9"}', ""])
    amount = rng.choice(["-1000", "400.50", "0", "-0.005", "1.005", "x", "12345.67"])
    lines.append(f"#PBUDGET {rng.choice(['0', '0', '-1'])} {month} {rng.choice(ACCOUNTS)} {tag} {amount}")
  return "\n".join(lines)


def _budget_file(rng: random.Random) -> list[Any]:
  existing = [
    {"account_number": number, "month": rng.choice(YEAR), "dimensions": rng.choice([{}, {"6": "H1"}, {"1": "K1", "6": "H2"}])}
    for number in rng.sample(["3010", "4010", "5010"], rng.randint(0, 3))
  ]
  options = {
    "yearMonths": rng.choice([YEAR, YEAR, BROKEN_YEAR]),
    "chart": CHART,
    "objects": ["6|H1", "6|H2", "1|K1", "20|H1"],
    "replace": rng.random() < 0.5,
    "existing": existing,
  }
  if rng.random() < 0.3:
    options["sign"] = rng.choice(["debit_positive", "revenue_positive"])
  return [_sie(rng) if rng.random() < 0.3 else _sheet(rng), options]


def _tag(name: str, body: str) -> str:
  return f"<{name}>{body}</{name}>" if body else ""


def _scheme(rng: random.Random, giro: str) -> str:
  scheme = rng.choice(["<Prtry>BGNR</Prtry>", "<Cd>bgnr</Cd>", "<Cd>BBAN</Cd>", ""])
  return _tag("Id", _tag("Othr", _tag("Id", giro) + _tag("SchmeNm", scheme)))


def _strd(rng: random.Random) -> str:
  code = rng.choice(["", "<Cd>CINV</Cd>", "<Cd>CREN</Cd>", "<Cd>cnfa</Cd>", "<Prtry>DEBN</Prtry>", "<Cd>PUOR</Cd>"])
  number = _tag("RfrdDocInf", _tag("Tp", _tag("CdOrPrtry", code)) + _tag("Nb", rng.choice(["1002", "K-7", "", " F  12 ", "A &amp; B"])))
  amounts = rng.choice(["", '<RmtdAmt Ccy="SEK">10.00</RmtdAmt>', '<CdtNoteAmt Ccy="SEK">10.00</CdtNoteAmt>'])
  reference = _tag("CdtrRefInf", _tag("Ref", rng.choice(["10017", "10025", "1002", " "]))) if rng.random() < 0.5 else ""
  return _tag("Strd", number * (rng.random() < 0.7) + _tag("RfrdDocAmt", amounts) + reference)


CAMT_AMOUNTS = ["100.00", "100", "+50.5", ".50", "7.", "100.005", "100.0500", "-5.00", "1 000.00", "", "0"]


def _amt(rng: random.Random, amount: str) -> str:
  currency = rng.choice([' Ccy="SEK"'] * 12 + [' Ccy="EUR"', " Ccy = 'sek'", ""])
  return f"<Amt{currency}>{amount}</Amt>"


def _tx(rng: random.Random, amount: str) -> str:
  ids = [_tag(name, rng.choice(["492950108394", "A1", ""])) for name in ("AcctSvcrRef", "PmtInfId", "TxId", "ClrSysRef") if rng.random() < 0.4]
  where = rng.random()
  own = _amt(rng, amount) if where < 0.3 else ""
  own += rng.choice(["", "", "<CdtDbtInd>CRDT</CdtDbtInd>", "<CdtDbtInd>DBIT</CdtDbtInd>"])
  details = _tag("AmtDtls", _tag("InstdAmt", _amt(rng, amount)) + _tag("TxAmt", _amt(rng, amount)) * (rng.random() < 0.8)) if 0.2 < where < 0.95 else ""
  organisation = _tag("Id", _tag("OrgId", _tag(rng.choice(["Othr", "Other"]), _tag("Id", rng.choice(["559123-4567", "165560160680", "12345", "0"])))))
  person = _tag("Nm", rng.choice([*NAMES, "A &#38; B"]).replace("O'Brien & Co", "O&apos;Brien &amp; Co")) + organisation * (rng.random() < 0.5)
  debtor = _tag("Dbtr", _tag("Pty", person) if rng.random() < 0.3 else person)
  payer = rng.choice(["", _tag("DbtrAcct", _tag("Id", _tag("IBAN", "SE3550000000054910000003"))), _tag("DbtrAcct", _scheme(rng, rng.choice(GIROS)))])
  receiver = _tag("CdtrAcct", _scheme(rng, rng.choice(GIROS[:2]))) if rng.random() < 0.6 else ""
  texts = [_tag(rng.choice(["Ustrd", "AddtlRmtInf"]), rng.choice(["Faktura  1004", "<![CDATA[a <b> & c]]>", "Tack"])) for _ in range(rng.choice([0, 0, 1, 2]))]
  remittance = _tag("RmtInf", "".join([*texts, *(_strd(rng) for _ in range(rng.choice([0, 1, 1, 2, 3])))]))
  comment = "<!-- <Amt>1</Amt> -->" if rng.random() < 0.05 else ""
  return _tag("TxDtls", _tag("Refs", "".join(ids)) + own + details + _tag("RltdPties", debtor + payer + receiver) + comment + remittance)


def _ntry(rng: random.Random) -> str:
  if rng.random() < 0.8:
    ore = [rng.choice([10000, 25050, 1, 99900, 5]) for _ in range(rng.choice([1, 1, 2, 3]))]
    amounts = [f"{o // 100}.{o % 100:02}" for o in ore]
    signs = [rng.choice([1, 1, 1, -1]) for _ in ore]
    total = abs(sum(o * sign for o, sign in zip(ore, signs, strict=True))) if rng.random() < 0.4 else sum(ore)
    stated = f"{total // 100}.{total % 100:02}"
  else:
    amounts, stated = [rng.choice(CAMT_AMOUNTS) for _ in range(rng.choice([0, 1, 1, 2]))], rng.choice(CAMT_AMOUNTS)
  status = rng.choice(["<Sts>BOOK</Sts>"] * 8 + ["<Sts><Cd>BOOK</Cd></Sts>", "<Sts>PDNG</Sts>", "<Sts><Cd>info</Cd></Sts>", ""])
  dates = ["<Dt>2026-12-01</Dt>", "<DtTm>2026-12-01T23:30:00+00:00</DtTm>", "<Dt>2026-12-03+01:00</Dt>", "<Dt>2026-13-01</Dt>", ""]
  count, serial = rng.choice(["1", "2", "x", ""]), rng.choice(["00012", "MSG-1", "123456", ""])
  batch = "".join(_tag("Btch", _tag("MsgId", serial) + _tag("NbOfTxs", count)) for _ in range(rng.choice([0, 0, 0, 1, 2])))
  fields = [
    _amt(rng, stated),
    _tag("CdtDbtInd", rng.choice(["CRDT"] * 10 + ["DBIT", "crdt"])),
    rng.choice([""] * 10 + ["<RvslInd>true</RvslInd>", "<RvslInd>1</RvslInd>", "<RvslInd>false</RvslInd>"]),
    status,
    _tag("BookgDt", rng.choice([dates[0], *dates])),
    _tag("ValDt", rng.choice(dates)),
    _tag("NtryDtls", batch + "".join(_tx(rng, amount) for amount in amounts)),
  ]
  return _tag("Ntry", "".join(fields))


def _ntfctn(rng: random.Random) -> str:
  ids = [_tag("Id", _tag("IBAN", "SE4550000000058398257466")), _scheme(rng, "50000000058398257466"), _scheme(rng, "9990128"), _scheme(rng, "123"), ""]
  typed = _tag("Tp", "<Prtry>BGNR</Prtry>") if rng.random() < 0.4 else ""
  name = _tag("Nm", rng.choice(["9990128", "999-0128", "Bolag 123 4567 AB", "12345678", ""]))
  currency = rng.choice(["<Ccy>SEK</Ccy>", "<Ccy>eur</Ccy>", ""])
  owner = _tag("Ownr", "<Nm>5550444</Nm><Id><OrgId><Othr><Id>5560160680</Id></Othr></OrgId></Id>") if rng.random() < 0.4 else ""
  account = _tag("Acct", rng.choice(ids) + typed + currency + name + owner) if rng.random() < 0.9 else ""
  return _tag("Ntfctn", "<Id>NTF-1</Id>" + account + "".join(_ntry(rng) for _ in range(rng.choice([0, 1, 2, 3]))))


def _camt054(rng: random.Random) -> list[str]:
  body = _tag("BkToCstmrDbtCdtNtfctn", "<GrpHdr><MsgId>MSG-1</MsgId></GrpHdr>" + "".join(_ntfctn(rng) for _ in range(rng.choice([1, 1, 2]))))
  xml = f'<?xml version="1.0" encoding="UTF-8"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.054.001.02">{body}</Document>'
  if rng.random() < 0.1:
    xml = xml.replace("</", "</ns2:").replace("<Ntry>", "<ns2:Ntry>").replace("<Ntfctn>", "<ns2:Ntfctn>")
  return [xml[: rng.randrange(len(xml))] if rng.random() < 0.05 else xml]


def _stated_opening_balance(rng: random.Random) -> list[Any]:
  accounts = ["1930", "1911", "1912", "2081", "2099", "0099", "1510"]
  amounts = [100.1, 0.2, -100.3, 0, 1.005, -10.075, 12500.5, 1e9, "12.5", "x", None]
  balances = [
    {"account": rng.choice([*accounts, 1510]), "amount": rng.choice(amounts), "yearIndex": rng.choice([0, 0, 0, -1])} for _ in range(rng.randint(0, 8))
  ]
  mappings = [
    {"sourceAccount": account, "sourceName": account, "targetAccount": rng.choice([account, "1930", "2099", ""]), "targetName": "", "confidence": 1}
    for account in accounts
    if rng.random() < 0.8
  ]
  manifest = rng.choice([{"effectiveOpeningBalances": balances, "input": {"mappings": mappings}}] * 12 + [{"input": {"mappings": mappings}}, {}, None])
  return [{"id": "import-1", "filename": rng.choice(["2019.SE", None]), "manifest": manifest}]


def run(module: str, export: str, cases: list[list[Any]], out: str, tmp: Path) -> None:
  fixture = tmp / f"{out}.json"
  fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), module, export, str(fixture), "--out", str(OUT / f"{out}.expected.json.gz")]
  subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(20261229)
  with tempfile.TemporaryDirectory() as folder:
    tmp = Path(folder)
    run("src/lib/import/bgmax/parser.ts", "parseBgMax", [_bg_max(rng) for _ in range(1200)], "parse_bg_max", tmp)
    run(str(HERE / "import_export_budget_file_oracle.ts"), "budgetFile", [_budget_file(rng) for _ in range(2000)], "budget_file", tmp)
    run("src/lib/import/camt054/parser.ts", "parseCamt054", [_camt054(rng) for _ in range(1500)], "parse_camt054", tmp)
    stated = [_stated_opening_balance(rng) for _ in range(500)]
    run("src/lib/import/opening-balance/sie-file.ts", "toSIEFileOpeningBalance", stated, "sie_file_opening_balance", tmp)


if __name__ == "__main__":
  main()
