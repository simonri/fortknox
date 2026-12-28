"""Record the bank file and source momskod parity fixtures from Accounted (PLAN 6.2; import_export.api.06).

  docs/port/tools/parity/setup.sh                                         # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_file_formats.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (src/lib/import/)                                  | Python                                               |
| ------------------------------ | ----------------------------------------------------- | ---------------------------------------------------- |
| parse_camt053                  | bank-file/formats/camt053.ts camt053Format.parse      | api.sie.bank_file.formats.camt053                    |
| read_bank_csv                  | bank-file/formats/handelsbanken.ts, ica-banken.ts,    | api.sie.bank_file.formats.{handelsbanken,ica_banken,  |
|                                | generic-csv.ts, through the oracle                    | generic_csv}                                         |
| detect_camt053                 | the same format's detect                              | the same                                             |
| source_vat_codes               | rc-basis-pairs.ts and account-vat-treatment.ts,       | api.sie.rc_basis_pairs, api.sie.account_vat_treatment |
|                                | through the oracle                                    |                                                      |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
CAMT053 = "src/lib/import/bank-file/formats/camt053.ts"

DATES = [
  *("2026-01-05", "2026-01-05+01:00", " 2026-02-28 ", "2026-02-30", "20260105", "", "nyss", "0001-01-01"),
  *("2026-08-31T22:01:00Z", "2026-09-01T00:01:00", "2026-11-15T23:30:00.123Z", "2026-03-29T01:30:00-0500", "2026-01-02T00:00"),
]
AMOUNTS = ["99.00", "1234.565", "0", "0.00", "-12.50", " 45.10 ", "1,234.50", "1 000.25", "12.5e3", "abc", "99999999999.99", ".5", "7", "1.005"]
REFERENCES = ["1", "REF-1", "ACSR-0001", "NOTPROVIDED", "notprovided", "E2E &amp; mer", " ", "1001000000017", "å&#228;&#xF6;", "&#0;&#1114112;&#x110000;&nbsp;"]
IBANS = ["SE45 5000 0000 0583 9825 7466", "se3550000000054910000003", "DE00000000000000000004", "123"]
NAMES = ["Kund &amp; Partner AB", " Leverantör GmbH ", "&#32;", "O&apos;Brien &lt;x&gt; &quot;y&quot;"]
TEXTS = ["Faktura 1001", "Månadsavgift\n rad två", "&#160;Kortköp", "  "]

ACCOUNTS = [
  *("1930", "2614", "2624", "2634", "2615", "2645", "3041", "3541", "4010", "4051", "4056", "4415", "4425", "4500", "4505", "4515", "4516", "4517"),
  *("4531", "4535", "4545", "4598", "4599", "5420", "5460", "6540", "6550", "7010", "9999", "12345", ""),
]
CODES = ["MP1", "MP2", "MP3", "BVMB", "HFS", "IVEU", "ITEU", "ITGLOB", "IV", "IT", "VTEU", "E", "FTEU", "ÖTEU", "OTTU", "MF", "UT", "XYZ", " iteu ", " ", ""]
LABELS = ["Försäljning 25%", "Inköp varor EU 12%", "Inköp tjänster EU, 6 procent", "Programvaror", "", "Inköp av varor från annat EU-land"]
TREATMENTS = ["standard_25", "exempt", "reverse_charge_eu_goods", "reverse_charge_eu_services", "export_goods", "import_goods"]


def run(module: str, export: str, cases: list[list[Any]], out: str, tmp: Path) -> None:
  fixture = tmp / f"{out}.json"
  fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), module, export, str(fixture), "--out", str(OUT / f"{out}.expected.json.gz")]
  subprocess.run(command, check=True)


def _maybe(rng: random.Random, share: float, xml: str) -> str:
  return xml if rng.random() < share else ""


def _party(rng: random.Random, role: str) -> str:
  name = rng.choice(NAMES)
  named = rng.choice([f"<{role}><Nm>{name}</Nm></{role}>", f"<{role}><Pty><Nm>{name}</Nm></Pty></{role}>", f"<{role}Nm>{name}</{role}Nm>"])
  return named + _maybe(rng, 0.6, f"<{role}Acct><Id><IBAN>{rng.choice(IBANS)}</IBAN></Id></{role}Acct>")


def _details(rng: random.Random) -> str:
  return (
    "<TxDtls>"
    + _maybe(rng, 0.7, f"<Refs>\n<EndToEndId>{rng.choice(REFERENCES)}</EndToEndId></Refs>")
    + _maybe(rng, 0.3, f'<Amt Ccy="USD">{rng.choice(AMOUNTS)}</Amt>')
    + _maybe(rng, 0.6, _party(rng, "Dbtr"))
    + _maybe(rng, 0.6, _party(rng, "Cdtr"))
    + _maybe(rng, 0.5, f"<RmtInf><Strd><CdtrRefInf><Tp><Cd>SCOR</Cd></Tp><Ref>{rng.choice(REFERENCES)}</Ref></CdtrRefInf></Strd></RmtInf>")
    + _maybe(rng, 0.5, f"<RmtInf><Ustrd>{rng.choice(TEXTS)}</Ustrd></RmtInf>")
    + "</TxDtls>"
  )


def _entry(rng: random.Random) -> str:
  status = rng.choice(["BOOK", "BOOK", "BOOK", "BOOK", "PDNG", "info", "<Cd>BOOK</Cd>", "<Cd>PDNG</Cd>"])
  currency = rng.choice([' Ccy="SEK"', " Ccy='EUR'", ' xml:lang="sv" Ccy="NOK"', ""])
  day = rng.choice(["Dt", "DtTm"])
  return (
    rng.choice(["<Ntry>", '<Ntry id="1">', "<Ntry\n>"])
    + _maybe(rng, 0.6, f"<NtryRef>{rng.choice(REFERENCES)}</NtryRef>")
    + _maybe(rng, 0.95, f"<Amt{currency}>{rng.choice(AMOUNTS)}</Amt>")
    + _maybe(rng, 0.95, f"<CdtDbtInd>{rng.choice(['CRDT', 'DBIT', 'DBIT', 'dbit'])}</CdtDbtInd>")
    + _maybe(rng, 0.9, f"<Sts>{status}</Sts>")
    + _maybe(rng, 0.9, f"<BookgDt><{day}>{rng.choice(DATES)}</{day}></BookgDt>")
    + _maybe(rng, 0.7, f"<ValDt><{day}>{rng.choice(DATES)}</{day}></ValDt>")
    + _maybe(rng, 0.6, f"<AcctSvcrRef>{rng.choice(REFERENCES)}</AcctSvcrRef>")
    + _maybe(rng, 0.5, "<BkTxCd><Domn><Cd>PMNT</Cd><Fmly><Cd>RCDT</Cd><SubFmlyCd>DMCT</SubFmlyCd></Fmly></Domn></BkTxCd>")
    + _maybe(rng, 0.2, "<BkTxCd><Domn><Cd>PMNT</Cd></Domn></BkTxCd>")
    + _maybe(rng, 0.2, f"<{(tag := rng.choice(['ClsgAvlblAmt', 'ClsgBookdAmt']))}>{rng.choice(AMOUNTS)}</{tag}>")
    + _maybe(rng, 0.8, f"<NtryDtls>{''.join(_details(rng) for _ in range(rng.choice([0, 1, 1, 1, 2, 3])))}</NtryDtls>")
    + _maybe(rng, 0.5, f"<AddtlNtryInf>{rng.choice(TEXTS)}</AddtlNtryInf>")
    + _maybe(rng, 0.98, "</Ntry>")
  )


def _statement(rng: random.Random, accounts: list[str]) -> str:
  number = rng.choice(accounts)
  account = f"<Acct><Id>{number}</Id>{_maybe(rng, 0.7, '<Ccy>' + rng.choice(['SEK', 'EUR']) + '</Ccy>')}</Acct>"
  return "<Stmt><Id>S1</Id>" + _maybe(rng, 0.8, account) + "\n".join(_entry(rng) for _ in range(rng.randint(0, 6))) + "</Stmt>"


def _document(rng: random.Random) -> str:
  numbers = [f"<IBAN>{IBANS[0]}</IBAN>", f"<IBAN>{IBANS[1]}</IBAN>", "<Othr><Id>6789 123 456 789</Id></Othr>", "<Othr><Id>12</Id></Othr>"]
  accounts = rng.sample(numbers, rng.choice([1, 1, 2]))
  body = "".join(_statement(rng, accounts) for _ in range(rng.choice([0, 1, 1, 1, 2, 3])))
  xml = f'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt>{body}</BkToCstmrStmt></Document>'
  if rng.random() < 0.3:
    xml = xml.replace("</", "\0").replace("<", "<ns2:").replace("\0", "</ns2:")
  return rng.choice(["", "", "\ufeff", "ï»¿"]) + '<?xml version="1.0"?>\r\n' + xml


def _voucher(rng: random.Random) -> dict[str, Any]:
  date = {"$date": f"2026-{rng.randint(1, 12):02}-{rng.randint(1, 28):02}T00:00:00.000Z"}
  if rng.random() < 0.3:
    lines = [(account, rng.choice([-1, 1]) * rng.choice([0, 100, 200, 250.5])) for account in rng.choices(ACCOUNTS[:-3], k=rng.randint(0, 7))]
  else:
    base, side = rng.choice([100, 120.5, 0.125, 1000]), rng.choice([1, 1, 1, -1])
    cost = rng.choice(["5420", "5460", "6540", "6550", "4051", "4535", "4010"])
    lines = [("1930", -base), (cost, base), ("2645", base * 0.25), (rng.choice(["2614", "2614", "2614", "2624", "2615"]), -base * 0.25)]
    if rng.random() < 0.6:
      lines += [(rng.choice(["4535", "4515", "4505", "4500", "4545"]), base), (rng.choice(["4598", "4599"]), -base)]
    if rng.random() < 0.1:
      lines += [("4531", base), ("4599", -base)]
    lines = [(account, side * amount) for account, amount in lines]
  return {"date": date, "lines": [{"account": account, "amount": amount} for account, amount in lines]}


def _mapping(rng: random.Random, account: str) -> dict[str, Any]:
  target = account if rng.random() < 0.9 else rng.choice(ACCOUNTS)
  mapping: dict[str, Any] = {"sourceAccount": account, "sourceName": rng.choice(LABELS), "targetAccount": target}
  if rng.random() < 0.4:
    reviewed = rng.random() < 0.6
    mapping |= {"defaultVatTreatment": rng.choice([None, *TREATMENTS]), "defaultVatRate": rng.choice([None, 0, 0.06, 0.12, 0.25])}
    mapping |= {"vatTreatmentSuggested": False, "vatTreatmentReviewed": reviewed, "requiresVatTreatmentReview": rng.random() < 0.5}
  return mapping


def _source_codes(rng: random.Random) -> list[Any]:
  favoured = ["ITEU", "IVEU", "ITGLOB"]
  codes = {account: rng.choice(favoured if rng.random() < 0.6 else CODES) for account in ACCOUNTS if rng.random() < 0.7}
  return [[_voucher(rng) for _ in range(rng.randint(0, 8))], [_mapping(rng, account) for account in ACCOUNTS], codes]


CSV_HEADERS = {
  "handelsbanken": [
    *("Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo", "Ledger date;Transaction date;Description;Amount;Balance", "Transaktionsdatum;Text;Belopp"),
    *('"Reskontradatum";"Beskrivning av köp";"Belopp SEK";"Saldo"', "Transaktionsdatum;Bokföringsdag;Text;Belopp", "Transaction date;Amount", "Datum;Text;Belopp"),
    "Reskontradatum och belopp;Text",
  ],
  "ica_banken": ["Datum;Text;Belopp;Saldo", '"DATUM";"Text";"Belopp"', "Saldo;Belopp;Text;Datum;Typ", '" Datum";Text;Belopp', "Datum;Belopp;Saldo", "Datum,Text,Belopp"],
}
CSV_PREAMBLE = [
  *("Kontonummer;6789 123 456 789", "Kontonummer: 1234 567 890", "Kontohavare;Andersson, Anna", "", "Period: 2024-01-01 - 2024-01-31", "Kontonr;12"),
  *("Saldo: 12 877,17", " ", "sep=;"),
]
CSV_DAYS = ["2024-01-15", "2024-01-14", "2026-02-28", "20260301", "15.01.2024", "03/04/2026", "2024/01/13", "2024-02-30", "nyss", "", '"2024-01-12"']
CSV_AMOUNTS = {
  "comma": ["-99,00", "25000,00", "-1 432,50", "\u2212139,00", "1.234,56", "0,00", "10,075", "0,1", "0,2", "1 500,50 kr", "+12,5"],
  "dot": ["-99.00", "25000.00", "1,234.56", "\u2013139.00", "1422.190", "0.5"],
  "undecided": ["349.000", "-45.000", "1,234", "0.000", "15", "-1500", "1 234"],
  "broken": ["", "abc", "100,00 SEK", "12,3,4", "-", '"'],
}
CSV_TEXTS = ["SPOTIFY AB", "Prel kortköp CLAS OHLSON", "PRELIMINÄR", "", '"BETALNING; FAKTURA, 100"', '"Kalle ""K"" AB"', " Hyra januari ", 'öppet "citat', "A;B"]


def _amount(rng: random.Random, style: str) -> str:
  return rng.choice(CSV_AMOUNTS["broken" if rng.random() < 0.05 else style])


def _style(rng: random.Random) -> str:
  return rng.choice(["comma", "comma", "comma", "dot", "undecided"])


def _bank_csv(rng: random.Random, bank: str) -> str:
  style = _style(rng)
  header = rng.choice(CSV_HEADERS[bank][:1] * 4 + CSV_HEADERS[bank])
  lines = [rng.choice(CSV_PREAMBLE) for _ in range(rng.choice([0, 0, 1, 2, 3, 6, 9, 12, 16]))]
  if rng.random() < 0.95:
    lines.append(header)
  for _ in range(rng.randint(0, 8)):
    cells = []
    for label in header.split(";"):
      lower = label.lower()
      if "dat" in lower or "dag" in lower:
        cells.append(CSV_DAYS[0] if rng.random() < 0.5 else rng.choice(CSV_DAYS))
      elif any(word in lower for word in ("belopp", "amount", "saldo", "balance")):
        cells.append(_amount(rng, style))
      else:
        cells.append(rng.choice(CSV_TEXTS))
    lines.append(";".join(cells if rng.random() < 0.95 else cells[: rng.randint(0, len(cells))]))
    if rng.random() < 0.05:
      lines.append(" ")
  return rng.choice(["", "", "\ufeff", "ï»¿"]) + rng.choice(["\n", "\r\n"]).join(lines)


def _generic_csv(rng: random.Random) -> list[Any]:
  style, delimiter = _style(rng), rng.choice([",", ";", "\t"])
  skip = rng.choice([0, 1, 1, 1, 3])
  lines = [delimiter.join(["Datum", "Text", "Belopp", "Saldo", "Ref", "Motpart"])] * skip
  for _ in range(rng.choice([0, 1, 2, 4, 5, 25])):
    cells = [rng.choice(CSV_DAYS[:7] * 3 + CSV_DAYS), rng.choice(CSV_TEXTS), *(_amount(rng, style) for _ in range(2)), rng.choice(["", "OCR 1 "]), rng.choice(CSV_TEXTS)]
    cells[2:4] = [f'"{cell}"' if delimiter in cell else cell for cell in cells[2:4]]
    lines.append(delimiter.join(cells if rng.random() < 0.95 else cells[:2]))
  mapping: dict[str, Any] = {"date": 0, "description": 1, "amount": 2, "delimiter": delimiter, "skip_rows": skip}
  mapping |= {"decimal_separator": rng.choice([",", ".", None]), "date_format": rng.choice(["YYYY-MM-DD", "MM/DD/YYYY"])}
  mapping |= {key: column for key, column in (("balance", 3), ("reference", 4), ("counterparty", 5)) if rng.random() < 0.6}
  return ["generic_csv", "\n".join(lines), mapping if rng.random() < 0.9 else None]


def main() -> None:
  rng = random.Random(20261228)
  documents = [_document(rng) for _ in range(1200)]
  openings = ["", " \n", "\ufeff", "ï»¿<", "<x>", "a;b\n", "sep=;\n<", '"camt.053";', "<BkToCstmrStmt>", "<BankToCustomerStatement/>", "<DOC camt.054>"]
  contents = [first + second for first in openings for second in ("", "camt.053", "BKTOCSTMRSTMT", ";1,00")]
  detected = [[content, name] for content in contents for name in ("utdrag.xml", "utdrag.XML", "utdrag.txt", "utdrag")]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    run(CAMT053, "camt053Format.parse", [[document] for document in documents], "parse_camt053", tmp)
    run(CAMT053, "camt053Format.detect", detected, "detect_camt053", tmp)
    run("parity:import_export_vat_codes_oracle.ts", "sourceVatCodes", [_source_codes(rng) for _ in range(800)], "source_vat_codes", tmp)
    csv = [[bank, _bank_csv(rng, bank), None] for bank in CSV_HEADERS for _ in range(700)]
    csv += [_generic_csv(rng) for _ in range(900)]
    run("parity:import_export_bank_csv_oracle.ts", "readBankCsv", csv, "read_bank_csv", tmp)


if __name__ == "__main__":
  main()
