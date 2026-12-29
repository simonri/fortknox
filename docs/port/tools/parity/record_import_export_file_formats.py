"""Record the bank file and source momskod parity fixtures from Accounted (PLAN 6.2; import_export.api.06, 07, 18).

  docs/port/tools/parity/setup.sh                                         # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_file_formats.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (src/lib/import/)                                  | Python                                               |
| ------------------------------ | ----------------------------------------------------- | ---------------------------------------------------- |
| parse_camt053                  | bank-file/formats/camt053.ts camt053Format.parse      | api.sie.bank_file.formats.camt053                    |
| read_bank_csv                  | bank-file/formats/handelsbanken.ts, ica-banken.ts,    | api.sie.bank_file.formats.{handelsbanken,ica_banken,  |
|                                | generic-csv.ts, through the oracle                    | generic_csv}                                         |
| read_swedish_bank_csv          | lansforsakringar.ts, lunar.ts, nordea.ts,             | api.sie.bank_file.formats.{lansforsakringar,lunar,   |
|                                | nordea-business.ts, northmill.ts, seb.ts, skandia.ts, | nordea,nordea_business,northmill,seb,skandia,        |
|                                | swedbank.ts, through the same oracle                  | swedbank}                                            |
| read_wise_csv                  | wise.ts, wise-statement.ts, through the same oracle   | api.sie.bank_file.formats.{wise,wise_statement}      |
| read_mynt_csv                  | mynt.ts, through the same oracle                      | api.sie.bank_file.formats.mynt                       |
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


SWEDISH_HEADERS = {
  "nordea": ["Datum,Transaktion,Kategori,Belopp,Saldo", '"DATUM",Transaktion,Kategori,"Belopp"', "Datum,Transaktions-ID,Titel,Belopp,Saldo", "Datum;Transaktion;Kategori;Belopp"],
  "nordea_business": [
    *("Bokföringsdag;Belopp;Avsändare;Mottagare;Namn;Rubrik;Saldo;Valuta", "Bokföringsdag;Värdedag;Betalningstyp;Betalare/Mottagare;Meddelande/Referens;Belopp;Saldo"),
    *("Bokföringsdatum;Valutadatum;Text;Belopp;Saldo", '"Bokforingsdatum";"Avsandare";"Mottagare";"Belopp"', "Datum;Typ;Text;Belopp", "Datum;Text;Summa"),
    *("Datum;Belopp;Avsändare;Mottagare;Namn;Ytterligare detaljer;Meddelande;Egna anteckningar;Saldo;Valuta;", "Bokföringsdag;Transaktionsdag;Text;Belopp"),
  ],
  "seb": [
    *("Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo", "Bokförd;Valutadatum;Text;Typ;Insättningar;Uttag;Bokfört saldo"),
    *("Bokförd;Valutadatum;Text;Typ;Insättningar/uttag;Bokfört saldo", "Bokforingsdatum,Valutadatum,Text/mottagare,Belopp,Saldo", "Datum;Text;Belopp;Saldo"),
    *("Valutadatum;Insattning;Uttag;Bokford", "Bokförd;Typ;Insättningar / Uttag", "Bokföringsdag;Valutadag;Insättning/Uttag;Bokfört saldo", "Bokförd;Valutadag;Uttag;Saldo"),
  ],
  "swedbank": [
    *("Radnr,Clnr,Kontonr,Produkt,Valuta,Bokfdag,Transdag,Valutadag,Referens,Text,Belopp,Saldo", "Clearingnummer,Kontonummer,Datum,Text,Belopp,Saldo"),
    *('"Radnr","Kontonr","Bokfdag","Referens","Beskrivning","Belopp"', "Bokfdag,Text,Belopp", "Radnummer,Text,Summa", "Bokföringsdatum,Text,Belopp"),
  ],
  "skandia": ["Datum;Beskrivning;Belopp;Saldo", "Datum;Beskrivning;Belopp;Saldo;Bankkategori", '"Datum";"Text";"Belopp"', "Bankkategori;Belopp;Saldo", "Datum,Beskrivning,Belopp"],
  "lunar": [
    *("Date,Time,Title,Amount,Balance,Transaction ID", "Date,Text,Amount,Balance", "Datum,Tid,Titel,Belopp,Balans,Transaktions-ID,Utländska belopp"),
    *("Date;Time;Title;Amount;Balance", "Date\tTitle\tText\tAmount\tBalance", "Date,Description,Amount,Running balance", "Titel,Balans,Datum"),
  ],
  "northmill": ["Bokföringsdag,Beskrivning,Belopp,Saldo,Valuta", '"Bokföringsdag","Beskrivning","Belopp"', "Bokföringsdag,Beskrivning Belopp", "Belopp,Bokföringsdag,Beskrivning", "Datum,Belopp"],
  "lansforsakringar": [
    *("Bokföringsdag;Transaktionsdag;Transaktionstyp;Meddelande;Belopp;Saldo", '"Datum";"Bokföringsdag";"Typ";"Text";"Belopp";"Saldo"', "Datum;Typ;Belopp"),
    *("Bokföringsdag,Transaktionsdag,Transaktionstyp,Meddelande,Belopp,Saldo", "Bokföringsdag;Transaktionsdag;Text;Insättning;Uttag;Saldo", "Bokförd;Datum;Belopp (kr)"),
    *("Transaktionsdatum;Datum;Specifikation;Beskrivning;Belopp SEK:;Bokfört saldo", "Bokföringsdag;Transaktionsdag;Valutadag;Text;Belopp", "Dag;Vad;Summa kronor"),
  ],
}
SWEDISH_PREAMBLE = {
  "swedbank": ["* Transaktionsrapport Period 2026-01-01 - 2026-01-31", "Kontouppgifter"],
  "northmill": ["Kontonummer,9750-8770139", "kontonummer ,12", 'Saldo,"251495,41",SEK', "Org. Nr,559538-6219", "", "Period,2025-10-01,2026-04-07"],
  "lansforsakringar": ["Kontoutdrag oktober 2025;;;;;", ";;;;;", '"Kontonummer";"Kontonamn";"";"Saldo"', '"90230000000";"Företagskonto";"";"54 000,00"', "Kontonummer: 9023 000 000", ""],
}
SWEDISH_STYLES = {"swedbank": ["dot", "dot", "comma", "undecided"], "seb": ["comma", "dot", "three", "undecided"]}
SWEDISH_AMOUNTS = {
  **CSV_AMOUNTS,
  "three": ["-349.000", "1422.190", "-5000.000", "0.500", "7724.690"],
  "spreadsheet": ["(2 000,00)", "300,00-", "\u22125,5", "12 500 kr", "-1234.5", "-500", "25000", "(-5,00)", "7,00 \u2212", "-1\u00a0234,56", "0,00-", "SEK", "()", "+3 000,00"],
}
SWEDISH_TEXTS = [*CSV_TEXTS, "Reserverat köp CLAS OHLSON", "Ingående saldo", "Summa", "Kortköp", "  "]
SPREADSHEET_DAYS = ["10/3/2025", "10/16/2025", "03/10/2025", "16/10/2025", "2025-10-03 14:05", "2025-10-03T14:05:09", "2025-13-40"]


def _swedish_cell(rng: random.Random, bank: str, label: str, style: str, delimiter: str) -> str:
  lower = label.lower()
  if any(word in lower for word in ("belopp", "amount", "saldo", "balan", "insätt", "insatt", "uttag", "summa")):
    empty = 0.45 if "uttag" in lower or "ins" in lower else 0.03
    cell = "" if rng.random() < empty else rng.choice(SWEDISH_AMOUNTS["broken" if rng.random() < 0.05 else style])
  elif "dat" in lower or "dag" in lower or "bokf" in lower:
    days = SPREADSHEET_DAYS if bank == "lansforsakringar" and rng.random() < 0.4 else CSV_DAYS
    cell = rng.choice(CSV_DAYS[:4]) if rng.random() < 0.6 else rng.choice(days)
  elif lower in ("clnr", "clearingnummer", "kontonr", "kontonummer"):
    cell = rng.choice(["8327", "8327", "8327", "1234567", ""]) if rng.random() < 0.15 else "12345678"
  elif lower == "valuta":
    cell = rng.choice(["SEK", "SEK", "EUR", ""])
  else:
    cell = rng.choice(SWEDISH_TEXTS)
  return f'"{cell}"' if '"' not in cell and (rng.random() < 0.2 or (delimiter in cell and rng.random() < 0.97)) else cell


def _swedish_bank_csv(rng: random.Random, bank: str) -> str:
  headers = SWEDISH_HEADERS[bank]
  header = rng.choice(headers[:1] * 2 + headers)
  delimiter = next(d for d in (";", "\t", ",") if d in header)
  labels = [cell.strip('"') for cell in header.split(delimiter)]
  style = rng.choice(SWEDISH_STYLES.get(bank, ["comma", "comma", "comma", "dot", "undecided"] + ["spreadsheet"] * 4 * (bank == "lansforsakringar")))
  lines = []
  if bank == "northmill" or rng.random() < (0.5 if bank in SWEDISH_PREAMBLE else 0.05):
    preamble = SWEDISH_PREAMBLE.get(bank, CSV_PREAMBLE)
    lines = [preamble[0] if rng.random() < 0.7 else rng.choice(preamble)] + [rng.choice(preamble) for _ in range(rng.choice([0, 0, 1, 2, 7, 20]))]
  if rng.random() < (0.75 if bank == "lansforsakringar" else 0.97):
    lines.append(header)
  swapped = rng.random() < 0.5
  for _ in range(rng.randint(0, 8)):
    cells = [_swedish_cell(rng, bank, label, style, delimiter) for label in labels]
    if bank == "lansforsakringar" and header not in lines and len(cells) > 2:
      cells[:2] = rng.choice([("2025-04-28", "2025-04-26"), ("2025-04-25", "2025-04-25"), ("2025-04-28", "2025-04-27")])[:: -1 if swapped else 1]
    lines.append(delimiter.join(cells if rng.random() < 0.95 else cells[: rng.randint(0, len(cells))]))
    if rng.random() < 0.08:
      lines.append(rng.choice([" ", header, "Oktober 2025", delimiter * 3]))
  return rng.choice(["", "", "", "\ufeff", "ï»¿", "sep=;\n"]) + rng.choice(["\n", "\r\n"]).join(lines)


WISE_LABELS = {
  "wise": [
    *("ID", "Status", "Direction", "Created on", "Finished on", "Source fee amount", "Source fee currency", "Target fee amount", "Target fee currency"),
    *("Source name", "Source amount (after fees)", "Source currency", "Target name", "Target amount (after fees)", "Target currency", "Exchange rate"),
    *("Reference", "Batch", "Created by", "Category", "Note"),
  ],
  "wise_statement": [
    *("TransferWise ID", "Date", "Amount", "Currency", "Description", "Payment Reference", "Running Balance", "Exchange From", "Exchange To"),
    *("Exchange Rate", "Payer Name", "Payee Name", "Payee Account Number", "Merchant", "Note", "Total fees"),
  ],
}
# The usual cells of a column, and the ones it seldom has.
WISE_CELLS = {
  "status": (["COMPLETED"], ["completed", " Completed", "CANCELLED", "pending", "REFUNDED", ""]),
  "direction": (["IN", "OUT"], ["in", " out ", "NEUTRAL", "Neutral", ""]),
  "date": (
    ["2026-07-13 13:39:01", "2026-07-13", "14/07/2026", "15-07-2026", "2026-07-16T08:00:00"],
    ["1-7-2026", "31-02-2026", "2026-02-30 10:00:00", "07-2026", "nyss", "", "16.07.2026 09:00"],
  ),
  "amount": (["100.0", "2500.0", "520.00", "0.35", "12.5"], ["", "0", "0.00", "-12.5", "12abc", "1,234.56", "1.005", "1 000,50", "0.004", "\u221299.90"]),
  "fee": (["", "", "0.00", "2.20", "0.35"], ["0", "-1.00", "fee?", "1.005", "12", " 1.50 "]),
  "currency": (["SEK"], ["USD", "eur", " SEK ", "", "KRONOR", "S3K"]),
  "exchange": ([""], ["100 USD", " "]),
  "text": (
    ["", "Exempelbolaget AB", "Supplier AB", "Lunch"],
    ['""Kvar"" AB', "Wise Charges for: TRANSFER-1", "Late FEE paid", "Coffee, två", " ", "wise avgift"],
  ),
}


def _wise_cell(rng: random.Random, label: str) -> str:
  lower = label.lower()
  if lower in ("id", "transferwise id"):
    return rng.choice([*(f"TRANSFER-{n}" for n in range(1, 7)), "PLAN_ORDER-9", ""])
  kinds = {"created on": "date", "finished on": "date", "exchange from": "exchange", "exchange to": "exchange", "total fees": "fee"}
  kind = "currency" if "currency" in lower else "fee" if "fee amount" in lower else "amount" if "amount" in lower else kinds.get(lower, lower)
  usual, seldom = WISE_CELLS.get(kind, WISE_CELLS["text"])
  return rng.choice(seldom if rng.random() < 0.08 else usual)


def _wise_csv(rng: random.Random, bank: str) -> str:
  labels = list(WISE_LABELS[bank])
  if rng.random() < 0.15:
    rng.shuffle(labels)
  if rng.random() < 0.15:
    labels.remove(rng.choice(labels))
  if rng.random() < 0.05:
    labels.append(rng.choice(labels))
  header = ",".join(f'"{label}"' if " " in label else label for label in labels)
  lines = [header.lower() if rng.random() < 0.1 else header]
  balance, newest_first = 100000, rng.random() < 0.5
  for _ in range(rng.randint(0, 8)):
    cells = {label: _wise_cell(rng, label) for label in labels}
    if bank == "wise_statement" and rng.random() < 0.9:
      # In öre: the balance moves by the row's amount, but for a fee now and then.
      moved = rng.choice([-1, 1]) * rng.randint(1, 500000)
      after = balance + (-moved if newest_first else moved) - (35 if rng.random() < 0.1 else 0)
      shown = balance if newest_first else after
      cells |= {"Amount": f"{moved / 100:.2f}", "Running Balance": rng.choice(["", "saldo"]) if rng.random() < 0.06 else f"{shown / 100:.2f}"}
      balance = after
    row = [cells[label] for label in labels]
    lines.append(
      ",".join(
        f'"{cell}"' if "," in cell or '"' in cell or rng.random() < 0.2 else cell for cell in (row if rng.random() < 0.96 else row[: rng.randint(0, len(row))])
      )
    )
    if rng.random() < 0.04:
      lines.append(rng.choice([" ", header]))
  return rng.choice(["", "", "", "\ufeff", "sep=,\n"]) + rng.choice(["\n", "\r\n"]).join(lines)


MYNT_LABELS = [
  *("Transaction date", "Settlement date", "Amount", "Currency", "Original amount", "Original currency", "VAT amount", "Reverse VAT", "Description"),
  *("Account", "Category", "Comment", "Settlement status", "Person", "Card number", "Project"),
]
MYNT_CELLS: dict[str, tuple[list[str], list[str]]] = {
  "date": (["2026-10-02", "2026-10-05", "2025-12-31", "20261009"], ["", "igår", "2026-13-40", "2026-10-02 13:45", " 2026-10-02T08:00:00 ", "02/10/2026"]),
  "amount": (["-436.65", "120.00", "-1129.04", "5000", "-0.29", "1.005"], ["", "abc", "0.00", "-0", "−12.50", "1 120,00", "1.234", "-1234567.891", "50 kr"]),
  "amount,": (["-436,65", "120,00", "-1 129,04", "5000", "-0,29"], ["", "abc", "0,00", "12.50", "1.234,5", "1,234", "(50,00)"]),
  "currency": (["SEK", "SEK", "SEK", "EUR"], ["", "sek", "kr", "US D", "Usd"]),
  "original amount": (["", "", "-99.00", "-1234.50", "-7"], ["0", "abc", "1,5", "-1234567.89"]),
  "original amount,": (["", "", "-99,00", "-1234,50", "-7"], ["0", "abc", "1.5"]),
  "original currency": (["", "", "EUR", "USD", "SEK"], ["eur", "kr", "EURO"]),
  "text": (["Kafé Test, Stockholm", "Testhotell Berlin", "Butik Test", "Top up", ""], ["Pärmar\noch  pennor", 'Bar "Kvar"', "a;b", " ", "Kafé", "x\u00a0y"]),
}


def _mynt_cell(rng: random.Random, label: str, delimiter: str) -> str:
  kind = "date" if label.endswith("date") or label == "Date" else label.lower()
  kind += "," if "amount" in kind and delimiter != "," else ""
  usual, seldom = MYNT_CELLS.get(kind, MYNT_CELLS["text"])
  return rng.choice(seldom if rng.random() < 0.08 else usual)


def _mynt_csv(rng: random.Random) -> str:
  labels, delimiter = list(MYNT_LABELS), rng.choice([",", ",", ";", "\t"])
  if rng.random() < 0.25:
    labels[:2] = ["Date"]
  if rng.random() < 0.15:
    rng.shuffle(labels)
  if rng.random() < 0.15:
    labels.remove(rng.choice(labels))
  if rng.random() < 0.05:
    labels.append(rng.choice([*labels, "Date"]))
  if rng.random() < 0.1:
    labels = [label.upper() + ":" for label in labels]

  def line(cells: list[str]) -> str:
    quoted = ['"' + cell.replace('"', '""') + '"' if any(ch in cell for ch in delimiter + '"\n') or rng.random() < 0.05 else cell for cell in cells]
    return delimiter.join(quoted)

  lines = ["Mynt rapport oktober 2026", *[""] * rng.randint(0, 2), *["Kort"] * rng.choice([0, 0, 8, 9, 10])] if rng.random() < 0.2 else []
  lines.append(line(labels))
  for _ in range(rng.randint(0, 7)):
    cells = [_mynt_cell(rng, label.rstrip(":").capitalize() if label.endswith(":") else label, delimiter) for label in labels]
    lines.append(line(cells if rng.random() < 0.95 else cells[: rng.randint(0, len(cells))]))
    if rng.random() < 0.05:
      lines.append(rng.choice(["", " ", delimiter * 3]))
  cut = delimiter + '"Butik' if rng.random() < 0.04 else ""
  return rng.choice(["", "", "", "\ufeff", f"sep={delimiter}\n"]) + rng.choice(["\n", "\r\n"]).join(lines) + cut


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
    swedish = [[bank, _swedish_bank_csv(rng, bank), None] for bank in SWEDISH_HEADERS for _ in range(600)]
    run("parity:import_export_bank_csv_oracle.ts", "readBankCsv", swedish, "read_swedish_bank_csv", tmp)
    wise = [[bank, _wise_csv(rng, bank), None] for bank in WISE_LABELS for _ in range(900)]
    run("parity:import_export_bank_csv_oracle.ts", "readBankCsv", wise, "read_wise_csv", tmp)
    run("parity:import_export_bank_csv_oracle.ts", "readBankCsv", [["mynt", _mynt_csv(rng), None] for _ in range(1500)], "read_mynt_csv", tmp)


if __name__ == "__main__":
  main()
