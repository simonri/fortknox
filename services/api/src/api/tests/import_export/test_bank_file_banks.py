"""Nordea's, Nordea Företag's, SEB's, Swedbank's, Skandia's, Lunar's and Northmill's CSV, and what holds whichever bank
wrote the file (port of their cases in src/lib/import/bank-file/__tests__/parser.test.ts)."""

import re
from collections.abc import Sequence
from decimal import Decimal

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.formats.lunar import LUNAR_FORMAT
from api.sie.bank_file.formats.northmill import NORTHMILL_FORMAT
from api.sie.bank_file.formats.seb import SEB_FORMAT
from api.sie.bank_file.parser import generate_external_id, generate_file_hash, parse_bank_file, to_raw_transaction, unread_rows
from api.sie.bank_file.types import BankFileFormatId, BankFileParseResult, ParsedBankTransaction
from api.tests.import_export import parser_fakes

NORDEA_HEADER = "Datum,Transaktion,Kategori,Belopp,Saldo"
NORDEA_ROWS = [
  '2024-01-15,SPOTIFY AB,,"-99,00","12 345,67"',
  '2024-01-14,ICA MAXI LINDHAGEN,,"-432,50","12 444,67"',
  '2024-01-13,LÖNEUTBETALNING,,"25 000,00","12 877,17"',
]
NORDEA_CSV = "\n".join([NORDEA_HEADER, *NORDEA_ROWS])
NORDEA_RESERVED_CSV = "\n".join([NORDEA_HEADER, NORDEA_ROWS[0], '2024-01-14,Reserverat köp CLAS OHLSON,,"-199,00","12 444,67"', NORDEA_ROWS[2]])

BUSINESS_HEADER = "Bokföringsdag;Belopp;Avsändare;Mottagare;Namn;Rubrik;Saldo;Valuta"
BUSINESS_CSV = "\n".join(
  [
    BUSINESS_HEADER,
    "2024-01-15;-99,00;;SPOTIFY AB;SPOTIFY AB;Kortköp;12 345,67;SEK",
    "2024-01-14;-432,50;;ICA MAXI;ICA MAXI LINDHAGEN;Kortköp;12 444,67;SEK",
    "2024-01-13;25 000,00;ARBETSGIVAREN AB;;ARBETSGIVAREN AB;Löneutbetalning;12 877,17;SEK",
  ]
)
BUSINESS_PARTY_CSV = "\n".join(
  [
    "Bokföringsdag;Värdedag;Betalningstyp;Betalare/Mottagare;Meddelande/Referens;Belopp;Saldo",
    "2024-01-15;2024-01-15;Kortbetalning;SPOTIFY AB;Spotify Premium;-99,00;12 345,67",
    "2024-01-14;2024-01-14;Kortbetalning;ICA MAXI;Dagligvaror;-432,50;12 444,67",
    "2024-01-13;2024-01-13;Inbetalning;ARBETSGIVAREN AB;Lön jan;25 000,00;12 877,17",
  ]
)
BUSINESS_SIMPLE_CSV = "\n".join(
  [
    "Bokföringsdatum;Valutadatum;Text;Belopp;Saldo",
    "2024-01-15;2024-01-15;SPOTIFY AB;-99,00;12 345,67",
    "2024-01-14;2024-01-14;ICA MAXI LINDHAGEN;-432,50;12 444,67",
    "2024-01-13;2024-01-13;LÖNEUTBETALNING;25 000,00;12 877,17",
  ]
)
BUSINESS_DATUM_CSV = "\n".join(
  [
    "Datum;Belopp;Avsändare;Mottagare;Namn;Ytterligare detaljer;Meddelande;Egna anteckningar;Saldo;Valuta;",
    "2026/03/02;-18,84;;;;Kortköp 260301 Google Workspace_elv;Google Workspac 7028;;10686,66;SEK;",
    "2026/02/04;-1,85;;;;AVGIFTER NORDEA;;;10705,50;SEK;",
    "2026/02/02;-87,14;;;;Kortköp 260201 Google Workspace_elv;Google Workspac 7028;;10707,35;SEK;",
    "2026/01/15;15000,00;KUNDFÖRETAG AB;;;;Inbetalning;;25707,35;SEK;",
  ]
)

SEB_HEADER = "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo"
SEB_CSV = "\n".join(
  [
    SEB_HEADER,
    "2024-01-15;2024-01-15;12345;SPOTIFY AB;-99,00;12345,67",
    "2024-01-14;2024-01-14;12346;HEMKÖP FRIDHEMSPLAN;-432,50;12444,67",
    "2024-01-13;2024-01-13;12347;LÖNEUTBETALNING;25000,00;12877,17",
  ]
)
SEB_PRIVAT_CSV = "\n".join(
  [
    "Bokföringsdatum;Valutadatum;Verifikationsnummer;Text;Belopp;Saldo",
    "2025-12-30;2025-12-31;0;RÄNTA;7,84;1241,16",
    "2025-09-15;2025-09-14;5490990004;53290171515;-1000,00;1233,32",
    "2024-10-31;2024-10-31;5841990687;H31520956893;433,16;5147,56",
  ]
)
SEB_SPLIT_HEADER = "Bokförd;Valutadatum;Text;Typ;Insättningar;Uttag;Bokfört saldo"
SEB_COMBINED_HEADER = "Bokförd;Valutadatum;Text;Typ;Insättningar/uttag;Bokfört saldo"
SEB_SPLIT_CSV = (
  f"\ufeff{SEB_SPLIT_HEADER}\r\n"
  + "2026-07-21;2026-07-21;SAN FRANCISC/26-07-20;Kortköp;;-89.44;433217.91\r\n"
  + "2026-07-18;2026-07-18;KUNDINBETALNING;Insättning;12500.00;;433307.35\r\n"
)
SEB_COMBINED_CSV = (
  f"\ufeff{SEB_COMBINED_HEADER}\r\n"
  + "2026-10-20;2026-10-20;BRIDGEKLUBBEN AVGIFT;Annan;-450.00;12000.00\r\n"
  + "2026-10-19;2026-10-18;BUTIKEN KORTKOP;Kortköp;-89.44;12450.00\r\n"
  + "2026-10-18;2026-10-18;KUNDINBETALNING;Insättning;1500.00;12539.44\r\n"
)
SEB_THREE_DECIMALS_CSV = (
  f"\ufeff{SEB_COMBINED_HEADER}\r\n"
  + "2026-10-21;2026-10-21;KORTKOP KAFE;Kortköp;-349.000;7724.690\r\n"
  + "2026-10-20;2026-10-20;KUNDINBETALNING;Insättning;1422.190;8073.690\r\n"
  + "2026-10-19;2026-10-19;OVERFORING;Annan;-5000.000;6651.500\r\n"
  + "2026-10-18;2026-10-18;RANTA;Annan;0.500;11651.500\r\n"
)
BARE_DATUM_CSV = "Datum;Text;Belopp;Saldo\n2026-02-01;SPOTIFY AB;-99,00;1000,00\n2026-02-02;LÖN;25000,00;26000,00"

SWEDBANK_HEADER = "Clearingnummer,Kontonummer,Datum,Text,Belopp,Saldo"
SWEDBANK_CSV = "\n".join(
  [
    "Kontouppgifter",
    SWEDBANK_HEADER,
    "8123,12345678,2024-01-15,SPOTIFY AB,-99.00,12345.67",
    "8123,12345678,2024-01-14,ICA MAXI,-432.50,12444.67",
    "8123,12345678,2024-01-13,LÖNEUTBETALNING,25000.00,12877.17",
  ]
)
SWEDBANK_BARE_CSV = "\n".join(
  [SWEDBANK_HEADER, "8123,12345678,2024-02-01,TELIA SVERIGE,-299.00,10000.00", "8123,12345678,2024-02-02,SKATTEVERKET INBETALNING,5000.00,15000.00"]
)
HANDELSBANKEN_CSV = "Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo\n2024-01-15;2024-01-15;SPOTIFY AB;-99,00;12345,67"

SKANDIA_CSV = "\n".join(
  [
    "Datum;Beskrivning;Belopp;Saldo",
    "2024-01-15;SPOTIFY AB;-99,00;12345,67",
    "2024-01-14;HEMKÖP FRIDHEMSPLAN;-432,50;12444,67",
    "2024-01-13;LÖNEUTBETALNING;25000,00;12877,17",
  ]
)
SKANDIA_CATEGORY_CSV = "\n".join(
  ["Datum;Beskrivning;Belopp;Saldo;Bankkategori", "2024-01-15;SPOTIFY AB;-99,00;12345,67;Underhållning", "2024-01-14;ICA MAXI;-432,50;12444,67;Livsmedel"]
)

LUNAR_CSV = "\n".join(
  [
    "Date,Text,Amount,Balance",
    '2024-01-15,SPOTIFY AB,"-99,00","12.345,67"',
    '2024-01-14,ICA MAXI LINDHAGEN,"-432,50","12.444,67"',
    '2024-01-13,LÖNEUTBETALNING,"25.000,00","12.877,17"',
  ]
)
LUNAR_2026 = [
  ["Date", "Time", "Title", "Amount", "Balance", "Transaction ID"],
  ["2026-06-30", "12:11", "Incoming payment", "12 345,00", "98 764,94", "7f0a4c9e-1111-2222-3333-444455556666"],
  ["2026-06-12", "05:47", "Fee", "-1,49", "86 419,94", "7f0a4c9e-1111-2222-3333-444455557777"],
  ["2026-05-12", "05:47", "Card purchase", "-2 500,00", "86 421,43", "7f0a4c9e-1111-2222-3333-444455558888"],
]
LUNAR_SWEDISH_CSV = "\ufeff" + "\n".join(
  [
    "Datum,Tid,Titel,Belopp,Balans,Transaktions-ID,Utländska belopp",
    '2026-08-15,21:30,Bankgironummer avgift,"-39,00","13 034,28",3464e5f2-aaaa-bbbb-cccc-111122223333,',
    '2026-08-15,08:38,Lunar Plan Essential,"-119,00","13 073,28",3464e5f2-aaaa-bbbb-cccc-444455556666,',
    '2026-08-13,20:12,STRIPE Shopi,"-5 058,13","13 192,28",3464e5f2-aaaa-bbbb-cccc-777788889999,"-456,30 EUR"',
  ]
)

NORTHMILL_CSV = "\n".join(
  [
    "Kontonummer,9750-8770139",
    'Saldo,"251495,41",SEK',
    "Kontohavare,Arcim Technology AB",
    "Org. Nr,559538-6219",
    "Period,2025-10-01,2026-04-07",
    *("", "", ""),
    "Bokföringsdag,Beskrivning,Belopp,Saldo,Valuta",
    '2026-04-01,Månadsavgift företagspaket april,"\u2212139,00","251495,41",SEK',
    '2026-01-22,200176580348155,"\u22121000,00","251912,41",SEK',
    '2025-10-16,092221155575,"400000,00","422005,00",SEK',
    '2025-10-01,Inbetalning av aktiekapital,"25000,00","25000,00",SEK',
  ]
)
UNKNOWN_CSV = "id,name,value,timestamp\n1,Widget A,100,2024-01-15T10:00:00\n2,Widget B,200,2024-01-16T11:00:00"
STATS = {"total_rows": 3, "parsed_rows": 3, "skipped_rows": 0, "total_income": 25000, "total_expenses": Decimal("-531.5")}


@pytest.fixture(autouse=True)
def _ported_formats(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.leave_stubs_out(monkeypatch)


def _detected(content: str) -> str | None:
  found = formats.detect_file_format(content, "export.csv")
  return found.id if found else None


def _d(*values: str) -> list[Decimal]:
  return [Decimal(value) for value in values]


def _amounts(result: BankFileParseResult) -> list[Decimal]:
  return [tx["amount"] for tx in result["transactions"]]


def _balances(result: BankFileParseResult) -> list[Decimal | None]:
  return [tx.get("balance") for tx in result["transactions"]]


def _descriptions(result: BankFileParseResult) -> list[str]:
  return [tx["description"] for tx in result["transactions"]]


def _dates(result: BankFileParseResult) -> list[str]:
  return [tx["date"] for tx in result["transactions"]]


def _parse(content: str, bank: BankFileFormatId) -> BankFileParseResult:
  """The file read by the bank that detection finds, every row of it."""
  result = parse_bank_file(content, "export.csv")
  assert (result["format"], result["issues"]) == (bank, [])
  return result


class TestDetection:
  @pytest.mark.parametrize(
    ("bank", "content"),
    [
      ("nordea", NORDEA_CSV),
      ("nordea", 'DATUM,TRANSAKTION,KATEGORI,BELOPP,SALDO\n2024-01-15,Test,,"-100,00","5000,00"'),
      # A Kontonummer in a transaction is no Northmill preamble.
      ("nordea", f'{NORDEA_HEADER}\n2024-01-15,Överföring kontonummer 1234,Inkomst,"100,00","1000,00"'),
      ("nordea_business", BUSINESS_CSV),
      ("nordea_business", BUSINESS_PARTY_CSV),
      ("nordea_business", BUSINESS_SIMPLE_CSV),
      ("nordea_business", BUSINESS_DATUM_CSV),
      ("seb", SEB_CSV),
      ("seb", SEB_PRIVAT_CSV),
      ("seb", SEB_SPLIT_CSV),
      ("seb", SEB_COMBINED_CSV),
      ("seb", f"sep=;\n{SEB_CSV}"),
      ("seb", "Bokföringsdag;Valutadag;Text;Belopp;Saldo\n2024-01-15;2024-01-15;Test;-100,00;5000,00"),
      ("seb", "Bokforingsdatum;Valutadag;Text;Belopp;Saldo\n2024-01-15;2024-01-15;Test;-100,00;5000,00"),
      (
        "seb",
        "Bokföringsdatum;Valutadatum;Verifikationsnummer;Text/mottagare;Belopp;Saldo\n2024-01-15;2024-01-15;123;camt.053 BkToCstmrStmt;-99,00;100,00",
      ),
      ("swedbank", SWEDBANK_CSV),
      ("swedbank", SWEDBANK_BARE_CSV),
      ("handelsbanken", HANDELSBANKEN_CSV),
      ("skandia", SKANDIA_CSV),
      ("skandia", SKANDIA_CATEGORY_CSV),
      ("skandia", "Bankkategori;Belopp;Saldo\nLivsmedel;-99,00;100,00"),
      ("lunar", LUNAR_CSV),
      # Its Transaktions-ID is no Transaktion: 117 rows were once titled "21:30".
      ("lunar", LUNAR_SWEDISH_CSV),
      ("northmill", NORTHMILL_CSV),
      (None, UNKNOWN_CSV),
      (None, ""),
      (None, "date,description,amount\n2024-01-15,Test,-100"),
    ],
  )
  def test_finds_the_bank_that_wrote_the_file(self, bank: str | None, content: str) -> None:
    assert _detected(content) == bank

  def test_a_wide_export_without_an_amount_column_seb_reads_is_not_sebs(self) -> None:
    header = "Kontohavare;Kontonr;IBAN;BIC;Kontoform;Valuta;Kontor;Bokföringsdag;Reskontradag;Valutadag;Referens;Insättning/Uttag;Bokfört saldo"
    wide = f"{header}\nAB;123;SE1;HANDSESS;Företag;SEK;01;2026-01-15;2026-01-15;2026-01-15;SPOTIFY;-99,00;12345,67"
    assert _detected(wide) != "seb"


class TestNordea:
  def test_reads_quoted_amounts_with_space_thousands(self) -> None:
    result = _parse(NORDEA_CSV, "nordea")
    assert result["format_name"] == "Nordea"
    assert result["transactions"][0] == {
      "date": "2024-01-15",
      "description": "SPOTIFY AB",
      "amount": Decimal(-99),
      "currency": "SEK",
      "balance": Decimal("12345.67"),
      "reference": None,
      "counterparty": None,
      "raw_line": NORDEA_ROWS[0],
    }
    assert (_amounts(result), _descriptions(result)[2]) == (_d("-99", "-432.5", "25000"), "LÖNEUTBETALNING")
    assert [tx.get("raw_line") for tx in result["transactions"]] == NORDEA_ROWS

  def test_leaves_pending_rows_out_without_a_warning(self) -> None:
    result = _parse(NORDEA_RESERVED_CSV, "nordea")
    assert _descriptions(result) == ["SPOTIFY AB", "LÖNEUTBETALNING"]
    assert (result["stats"]["skipped_rows"], result["stats"]["parsed_rows"], unread_rows(result)) == (1, 2, [])

  def test_keeps_swedish_letters(self) -> None:
    rows = ['2024-03-01,GÖTEBORGS HAMNCAFÉ,,"-85,00","5 000,00"', '2024-03-02,ÅHLENS CITY,,"-249,00"', '2024-03-03,ÄRLA GÅRD AB,,"1 200,00","5 951,00"']
    assert _descriptions(_parse("\n".join([NORDEA_HEADER, *rows]), "nordea")) == ["GÖTEBORGS HAMNCAFÉ", "ÅHLENS CITY", "ÄRLA GÅRD AB"]

  def test_reads_a_file_with_only_a_header(self) -> None:
    result = _parse(f"{NORDEA_HEADER}\n", "nordea")
    assert (result["transactions"], result["date_from"], result["date_to"]) == ([], None, None)
    assert (result["stats"]["total_rows"], result["stats"]["parsed_rows"]) == (0, 0)

  def test_sums_and_dates_the_rows(self) -> None:
    result = _parse(NORDEA_CSV, "nordea")
    assert (result["stats"], result["date_from"], result["date_to"]) == (STATS, "2024-01-13", "2024-01-15")

  def test_rounds_the_totals_as_accounted_does(self) -> None:
    rows = [f'2024-01-0{i},TX{i},,"-0,{i}0","100,00"' for i in (1, 2, 3)]
    assert _parse("\n".join([NORDEA_HEADER, *rows]), "nordea")["stats"]["total_expenses"] == Decimal("-0.6")

  def test_finds_the_first_and_last_date_in_any_order(self) -> None:
    rows = [f'{day},TX,,"-10,00","1000,00"' for day in ("2024-12-31", "2024-01-01", "2024-06-15")]
    result = _parse("\n".join([NORDEA_HEADER, *rows]), "nordea")
    assert (result["date_from"], result["date_to"]) == ("2024-01-01", "2024-12-31")
    single = _parse("\n".join([NORDEA_HEADER, rows[2]]), "nordea")
    assert (single["date_from"], single["date_to"]) == ("2024-06-15", "2024-06-15")

  @pytest.mark.parametrize("content", [NORDEA_CSV.replace("\n", "\r\n") + "\r\n", f"\ufeff{NORDEA_CSV}", f"{NORDEA_CSV}\n\n\n"])
  def test_reads_past_line_endings_a_byte_order_mark_and_blank_lines(self, content: str) -> None:
    assert _amounts(_parse(content, "nordea")) == _d("-99", "-432.5", "25000")

  def test_warns_of_a_row_without_an_amount(self) -> None:
    result = parse_bank_file(f'{NORDEA_HEADER}\n2024-01-15,SPOTIFY AB,,"abc","12 345,67"\n2024-01-14,VALID TX,,"-50,00","12 395,67"\n2024-01-13,X', "n.csv")
    assert (_descriptions(result), result["stats"]["skipped_rows"]) == (["VALID TX"], 2)
    assert result["issues"] == [
      {"row": 2, "message": "Invalid amount: abc", "severity": "warning"},
      {"row": 4, "message": "Too few columns", "severity": "warning"},
    ]

  @pytest.mark.parametrize(("amount", "balance", "read"), [("1 500 000,00", "2 000 000,00", ("1500000", "2000000")), ("0,00", "5 000,00", ("0", "5000"))])
  def test_reads_large_amounts_and_zero(self, amount: str, balance: str, read: tuple[str, str]) -> None:
    result = _parse(f'{NORDEA_HEADER}\n2024-01-15,TX,,"{amount}","{balance}"', "nordea")
    assert [*_amounts(result), *_balances(result)] == _d(*read)


class TestNordeaBusiness:
  def test_reads_the_classic_layout(self) -> None:
    result = _parse(BUSINESS_CSV, "nordea_business")
    assert result["format_name"] == "Nordea Företag"
    assert (_dates(result), _amounts(result)) == (["2024-01-15", "2024-01-14", "2024-01-13"], _d("-99", "-432.5", "25000"))
    assert _balances(result) == _d("12345.67", "12444.67", "12877.17")
    assert _descriptions(result) == ["SPOTIFY AB - Kortköp", "ICA MAXI LINDHAGEN - Kortköp", "ARBETSGIVAREN AB - Löneutbetalning"]
    # The receiver of an expense, the sender of an income.
    assert [tx.get("counterparty") for tx in result["transactions"]] == ["SPOTIFY AB", "ICA MAXI", "ARBETSGIVAREN AB"]
    assert {tx["currency"] for tx in result["transactions"]} == {"SEK"}
    assert [tx.get("raw_line") for tx in result["transactions"]] == BUSINESS_CSV.split("\n")[1:]
    assert (result["stats"], result["date_from"], result["date_to"]) == (STATS, "2024-01-13", "2024-01-15")

  def test_keeps_swedish_letters(self) -> None:
    rows = [f"2024-03-01;-85,00;;{name};{name};Kortköp;5 000,00;SEK" for name in ("GÖTEBORGS HAMNCAFÉ", "ÅHLENS CITY", "ÄRLA GÅRD AB")]
    result = _parse("\n".join([BUSINESS_HEADER, *rows]), "nordea_business")
    assert [tx.get("counterparty") for tx in result["transactions"]] == ["GÖTEBORGS HAMNCAFÉ", "ÅHLENS CITY", "ÄRLA GÅRD AB"]

  def test_reads_a_file_with_only_a_header(self) -> None:
    result = _parse(f"{BUSINESS_HEADER}\n", "nordea_business")
    assert (result["transactions"], result["date_from"], result["stats"]["parsed_rows"]) == ([], None, 0)

  def test_reads_the_layout_with_one_party_column(self) -> None:
    result = _parse(BUSINESS_PARTY_CSV, "nordea_business")
    assert _descriptions(result) == ["Kortbetalning - Spotify Premium", "Kortbetalning - Dagligvaror", "Inbetalning - Lön jan"]
    assert [tx.get("counterparty") for tx in result["transactions"]] == ["SPOTIFY AB", "ICA MAXI", "ARBETSGIVAREN AB"]
    assert (_dates(result)[0], _amounts(result)) == ("2024-01-15", _d("-99", "-432.5", "25000"))

  def test_reads_the_layout_with_one_text_column(self) -> None:
    result = _parse(BUSINESS_SIMPLE_CSV, "nordea_business")
    assert _descriptions(result) == ["SPOTIFY AB", "ICA MAXI LINDHAGEN", "LÖNEUTBETALNING"]
    assert (_amounts(result), result["stats"]) == (_d("-99", "-432.5", "25000"), STATS)

  def test_reads_the_layout_with_datum_and_slash_dates(self) -> None:
    result = _parse(BUSINESS_DATUM_CSV, "nordea_business")
    assert _dates(result) == ["2026-03-02", "2026-02-04", "2026-02-02", "2026-01-15"]
    assert _descriptions(result)[:2] == ["Kortköp 260301 Google Workspace_elv", "AVGIFTER NORDEA"]
    first, last = result["transactions"][0], result["transactions"][3]
    assert (first["amount"], first.get("balance"), first["currency"]) == (Decimal("-18.84"), Decimal("10686.66"), "SEK")
    assert (last["amount"], last.get("counterparty")) == (Decimal(15000), "KUNDFÖRETAG AB")
    assert result["stats"] == {"total_rows": 4, "parsed_rows": 4, "skipped_rows": 0, "total_income": 15000, "total_expenses": Decimal("-107.83")}
    assert (result["date_from"], result["date_to"]) == ("2026-01-15", "2026-03-02")


def _money(result: BankFileParseResult) -> list[tuple[Decimal, Decimal | None]]:
  return list(zip(_amounts(result), _balances(result), strict=True))


def _pairs(*pairs: tuple[str, str]) -> list[tuple[Decimal, Decimal]]:
  return [(Decimal(amount), Decimal(balance)) for amount, balance in pairs]


class TestSebKontoutdrag:
  def test_reads_the_columns_by_their_labels(self) -> None:
    result = _parse(SEB_CSV, "seb")
    assert (result["format_name"], result["stats"]) == ("SEB", STATS)
    assert (_dates(result)[0], _descriptions(result)) == ("2024-01-15", ["SPOTIFY AB", "HEMKÖP FRIDHEMSPLAN", "LÖNEUTBETALNING"])
    assert _money(result) == _pairs(("-99", "12345.67"), ("-432.5", "12444.67"), ("25000", "12877.17"))

  def test_reads_an_undiacritic_header(self) -> None:
    csv = "Bokforingsdatum;Valutadag;Verifikationsnummer;Text;Belopp;Saldo\n2024-01-15;2024-01-15;12345;TEST;-50,00;1000,00"
    assert _amounts(_parse(csv, "seb")) == _d("-50")

  def test_reads_the_private_bank_layout(self) -> None:
    result = _parse(SEB_PRIVAT_CSV, "seb")
    assert (_dates(result), _descriptions(result)[0]) == (["2025-12-30", "2025-09-15", "2024-10-31"], "RÄNTA")
    assert _money(result) == _pairs(("7.84", "1241.16"), ("-1000", "1233.32"), ("433.16", "5147.56"))

  def test_keeps_decimal_commas_and_space_thousands(self) -> None:
    result = parse_bank_file(
      f"{SEB_HEADER}\n2026-10-21;2026-10-21;1;KORTKOP;-349,00;12 345,67\n2026-10-20;2026-10-20;2;LON;25 000,00;12 694,67", "k.csv", "seb"
    )
    assert _money(result) == _pairs(("-349", "12345.67"), ("25000", "12694.67"))

  def test_warns_of_a_row_without_a_date(self) -> None:
    result = parse_bank_file(f"{SEB_HEADER}\nnot-a-date;2024-01-15;1;SPOTIFY AB;-99,00;1,00\n2024-01-14;2024-01-14;2;VALID TX;-50,00;2,00", "seb.csv")
    assert (_descriptions(result), result["stats"]["skipped_rows"]) == (["VALID TX"], 1)
    assert result["issues"] == [{"row": 2, "message": "Ogiltigt datum: not-a-date", "severity": "warning"}]

  def test_reads_commas_and_a_bare_datum_when_chosen_without_claiming_them(self) -> None:
    rows = ['2024-01-15,2024-01-15,12345,SPOTIFY AB,"-99,00","12345,67"', '2024-01-14,2024-01-14,12346,HEMKÖP,"-432,50","12444,67"']
    commas = parse_bank_file("\n".join([SEB_HEADER.replace(";", ","), *rows]), "seb.csv", "seb")
    assert (commas["format"], _descriptions(commas)) == ("seb", ["SPOTIFY AB", "HEMKÖP"])
    assert _money(commas) == _pairs(("-99", "12345.67"), ("-432.5", "12444.67"))
    assert not SEB_FORMAT.detect(BARE_DATUM_CSV, "seb.csv")
    bare = parse_bank_file(BARE_DATUM_CSV, "seb.csv", "seb")
    assert (bare["format"], _amounts(bare)) == ("seb", _d("-99", "25000"))


class TestSebTransaktioner:
  def test_reads_the_amount_split_over_two_columns_also_when_seb_is_chosen(self) -> None:
    result = _parse(SEB_SPLIT_CSV, "seb")
    assert (_dates(result), _descriptions(result)[0]) == (["2026-07-21", "2026-07-18"], "SAN FRANCISC/26-07-20")
    assert _money(result) == _pairs(("-89.44", "433217.91"), ("12500", "433307.35"))
    # No note that another format was used.
    assert parse_bank_file(SEB_SPLIT_CSV, "transaktioner.csv", "seb") == result

  def test_takes_an_unsigned_uttag_for_an_expense(self) -> None:
    result = parse_bank_file(f"{SEB_SPLIT_HEADER}\n2026-07-21;2026-07-21;BANKAVGIFT;Avgift;;120.00;1000.00", "t.csv", "seb")
    assert _amounts(result) == _d("-120")

  def test_skips_a_row_with_neither_amount(self) -> None:
    rows = "2026-07-21;2026-07-21;SPÄRRAD RAD;Info;;;1000.00\n2026-07-20;2026-07-20;KORTKÖP;Kortköp;;-50.00;950.00"
    result = parse_bank_file(f"{SEB_SPLIT_HEADER}\n{rows}", "t.csv", "seb")
    assert (_amounts(result), result["stats"]["skipped_rows"]) == (_d("-50"), 1)

  def test_reads_the_one_signed_column(self) -> None:
    result = _parse(SEB_COMBINED_CSV, "seb")
    assert _descriptions(result) == ["BRIDGEKLUBBEN AVGIFT", "BUTIKEN KORTKOP", "KUNDINBETALNING"]
    assert (_dates(result), _money(result)) == (
      ["2026-10-20", "2026-10-19", "2026-10-18"],
      _pairs(("-450", "12000"), ("-89.44", "12450"), ("1500", "12539.44")),
    )
    assert (result["stats"]["total_income"], result["stats"]["total_expenses"]) == (1500, Decimal("-539.44"))

  def test_hands_the_balance_and_the_banks_id_to_the_ingest(self) -> None:
    raw = to_raw_transaction(_parse(SEB_COMBINED_CSV, "seb")["transactions"][0], "seb", 0)
    assert (raw.get("balance_after"), raw["description"], raw.get("import_source")) == (Decimal(12000), "BRIDGEKLUBBEN AVGIFT", "csv_seb")
    assert re.fullmatch(r"seb_[0-9a-f]{16}", raw["external_id"])
    without: ParsedBankTransaction = {"date": "2026-10-20", "description": "X", "amount": Decimal(-1), "currency": "SEK", "balance": None, "raw_line": ""}
    assert to_raw_transaction(without, "seb", 0).get("balance_after") is None

  def test_reads_three_decimals_as_ore_by_the_files_other_cells(self) -> None:
    result = _parse(SEB_THREE_DECIMALS_CSV, "seb")
    assert _money(result) == _pairs(("-349", "7724.69"), ("1422.19", "8073.69"), ("-5000", "6651.5"), ("0.5", "11651.5"))

  @pytest.mark.parametrize(
    ("header", "rows", "read"),
    [
      (
        SEB_SPLIT_HEADER,
        ["2026-10-21;2026-10-21;KORTKOP;Kortköp;;-349.000;651.000", "2026-10-20;2026-10-20;INSATTNING;Insättning;250.500;;1000.000"],
        [("-349", "651"), ("250.5", "1000")],
      ),
      # No cell decides, so the layout's own mark does.
      (SEB_COMBINED_HEADER, ["2026-10-21;2026-10-21;KORTKOP;Kortköp;-349.000;651.000"], [("-349", "651")]),
    ],
  )
  def test_reads_three_decimals_in_every_layout(self, header: str, rows: Sequence[str], read: list[tuple[str, str]]) -> None:
    assert _money(parse_bank_file("\n".join([header, *rows]), "t.csv", "seb")) == _pairs(*read)


def _swedbank(*cells: str) -> BankFileParseResult:
  header = "Radnr,Clnr,Kontonr,Produkt,Valuta,Bokfdag,Transdag,Valutadag,Referens,Text,Belopp,Saldo"
  rows = [f'{i},8327,1234567,Konto,SEK,2026-01-05,2026-01-05,2026-01-05,Ref,Text,"{cell}","{cell}"' for i, cell in enumerate(cells, 1)]
  return parse_bank_file("\n".join(["* Transaktionsrapport Period 2026-01-01 - 2026-01-31", header, *rows]), "swedbank.csv", "swedbank")


class TestSwedbank:
  def test_reads_decimal_dots_below_the_line_about_the_report(self) -> None:
    result = _parse(SWEDBANK_CSV, "swedbank")
    assert (result["format_name"], result["stats"]) == ("Swedbank", STATS)
    assert _descriptions(result) == ["SPOTIFY AB", "ICA MAXI", "LÖNEUTBETALNING"]
    assert (_dates(result), _money(result)) == (
      ["2024-01-15", "2024-01-14", "2024-01-13"],
      _pairs(("-99", "12345.67"), ("-432.5", "12444.67"), ("25000", "12877.17")),
    )

  def test_reads_a_file_that_starts_with_its_header(self) -> None:
    assert _amounts(_parse(SWEDBANK_BARE_CSV, "swedbank")) == _d("-299", "5000")

  def test_describes_a_row_by_its_counterparty_and_names_the_account(self) -> None:
    result = _swedbank("-1.00")
    [tx] = result["transactions"]
    assert (tx["description"], tx.get("counterparty")) == ("Ref: Text", "Ref")
    assert result.get("account") == {"iban": None, "clearing": "8327", "account_number": "1234567"}

  @pytest.mark.parametrize(
    ("cell", "amount"),
    [("-1 234.56", "-1234.56"), ("1,234.56", "1234.56"), ("\u22121500.00", "-1500"), ("349.000", "349"), ("1422.190", "1422.19"), ("100.00", "100")],
  )
  def test_reads_a_cell_under_its_documented_dot(self, cell: str, amount: str) -> None:
    assert _money(_swedbank(cell)) == _pairs((amount, amount))

  def test_goes_by_the_file_when_its_cells_prove_a_comma(self) -> None:
    assert _amounts(_swedbank("-1 234,56", "-1.234,56")) == _d("-1234.56", "-1234.56")


class TestSkandia:
  def test_reads_the_rows(self) -> None:
    result = _parse(SKANDIA_CSV, "skandia")
    assert (result["format_name"], result["stats"]) == ("Skandia", STATS)
    assert (_dates(result)[0], _descriptions(result)) == ("2024-01-15", ["SPOTIFY AB", "HEMKÖP FRIDHEMSPLAN", "LÖNEUTBETALNING"])
    assert (_amounts(result), _balances(result)[0]) == (_d("-99", "-432.5", "25000"), Decimal("12345.67"))
    assert (result["date_from"], result["date_to"]) == ("2024-01-13", "2024-01-15")

  def test_reads_a_file_with_a_bankkategori(self) -> None:
    assert _amounts(_parse(SKANDIA_CATEGORY_CSV, "skandia")) == _d("-99", "-432.5")


def _lunar_2026(delimiter: str) -> str:
  return "\n".join(delimiter.join(f'"{cell}"' if delimiter in cell else cell for cell in row) for row in LUNAR_2026)


class TestLunar:
  def test_reads_the_older_export_with_dot_thousands(self) -> None:
    result = _parse(LUNAR_CSV, "lunar")
    assert (result["format_name"], result["stats"]) == ("Lunar", STATS)
    assert (_dates(result)[0], _descriptions(result)[0]) == ("2024-01-15", "SPOTIFY AB")
    assert _money(result) == _pairs(("-99", "12345.67"), ("-432.5", "12444.67"), ("25000", "12877.17"))
    assert (result["date_from"], result["date_to"]) == ("2024-01-13", "2024-01-15")
    grouped = _parse('Date,Text,Amount,Balance\n2024-01-15,PAYMENT,"1.234,56","10.000,00"', "lunar")
    assert _money(grouped) == _pairs(("1234.56", "10000"))

  @pytest.mark.parametrize("content", [f"\ufeff{_lunar_2026(',')}", _lunar_2026(";"), f"\ufeff{_lunar_2026('\t')}"])
  def test_reads_the_2026_export_between_commas_semicolons_or_tabs(self, content: str) -> None:
    result = _parse(content, "lunar")
    assert _descriptions(result) == ["Incoming payment", "Fee", "Card purchase"]
    assert _money(result) == _pairs(("12345", "98764.94"), ("-1.49", "86419.94"), ("-2500", "86421.43"))
    assert (result["stats"]["total_income"], result["stats"]["total_expenses"]) == (12345, Decimal("-2501.49"))
    assert (result["date_from"], result["date_to"]) == ("2026-05-12", "2026-06-30")

  def test_describes_a_swedish_exports_rows_by_titel_not_tid(self) -> None:
    result = _parse(LUNAR_SWEDISH_CSV, "lunar")
    assert _descriptions(result) == ["Bankgironummer avgift", "Lunar Plan Essential", "STRIPE Shopi"]
    assert _amounts(result) == _d("-39", "-119", "-5058.13")

  @pytest.mark.parametrize(
    "content",
    [
      "Datum;Text;Belopp;Saldo\n2024-01-15;SPOTIFY;-99,00;100,00",
      "Date,Description,Amount,Running Balance\n2024-01-15,SPOTIFY,-99.00,100.00",
      "Update,Context,Amounts,Balances\n1,2,3,4",
    ],
  )
  def test_does_not_claim_a_header_that_only_resembles_its_own(self, content: str) -> None:
    assert not LUNAR_FORMAT.detect(content, "x.csv")


class TestNorthmill:
  def test_reads_the_rows_below_the_account_and_their_unicode_minus(self) -> None:
    result = _parse(NORTHMILL_CSV, "northmill")
    assert (result["format_name"], _descriptions(result)[0]) == ("Northmill", "Månadsavgift företagspaket april")
    assert _money(result) == _pairs(("-139", "251495.41"), ("-1000", "251912.41"), ("400000", "422005"), ("25000", "25000"))
    assert result["stats"] == {"total_rows": 4, "parsed_rows": 4, "skipped_rows": 0, "total_income": 425000, "total_expenses": -1139}
    assert result.get("account") == {"iban": None, "clearing": None, "account_number": "9750-8770139"}

  def test_is_known_by_its_account_line(self) -> None:
    assert not NORTHMILL_FORMAT.detect(NORTHMILL_CSV.split("\n", 1)[1], "Northmill.csv")

  def test_takes_the_period_from_the_rows_not_the_period_line(self) -> None:
    result = NORTHMILL_FORMAT.parse(NORTHMILL_CSV)
    assert (result["date_from"], result["date_to"]) == ("2025-10-01", "2026-04-01")


class TestChosenFormat:
  def test_a_choice_that_reads_the_file_stands_whatever_detection_says(self) -> None:
    assert _detected(NORDEA_CSV) == "nordea"
    result = parse_bank_file(NORDEA_CSV, "nordea.csv", "seb")
    assert (result["format"], _amounts(result), result["issues"]) == ("seb", _d("-99", "-432.5", "25000"), [])

  @pytest.mark.parametrize(
    ("content", "bank", "name", "rows"), [(SWEDBANK_CSV, "swedbank", "Swedbank", 3), (HANDELSBANKEN_CSV, "handelsbanken", "Handelsbanken", 1)]
  )
  def test_a_choice_that_reads_nothing_gives_way_to_the_detected_format_and_says_so(self, content: str, bank: str, name: str, rows: int) -> None:
    result = parse_bank_file(content, "export.csv", "seb")
    assert (result["format"], len(result["transactions"])) == (bank, rows)
    assert result["issues"] == [{"row": 0, "message": f"Filen matchade inte det valda formatet (SEB) och tolkades istället som {name}.", "severity": "info"}]

  def test_keeps_the_chosen_formats_error_when_no_other_reads_the_file(self) -> None:
    result = parse_bank_file(UNKNOWN_CSV, "unknown.csv", "seb")
    assert (result["format"], result["transactions"]) == ("seb", [])
    assert result["issues"] == [{"row": 1, "message": "Kunde inte identifiera nödvändiga kolumner (datum, belopp)", "severity": "error"}]

  def test_never_reroutes_the_mapped_csv(self) -> None:
    assert parse_bank_file(NORDEA_CSV, "nordea.csv", "generic_csv")["format"] == "generic_csv"

  def test_answers_an_unknown_format_with_an_error(self) -> None:
    result = parse_bank_file(NORDEA_CSV, "test.csv", "unknown_format")  # type: ignore[arg-type]
    assert (result["format"], result["format_name"], result["transactions"]) == ("unknown_format", "Unknown", [])
    assert result["issues"] == [{"row": 0, "message": "Okänt format: unknown_format", "severity": "error"}]
    assert formats.get_format("nonexistent") is None  # type: ignore[arg-type]


class TestNoFormat:
  def test_names_the_supported_banks(self) -> None:
    result = parse_bank_file(UNKNOWN_CSV, "unknown.csv")
    [issue] = result["issues"]
    assert (result["format"], result["format_name"], result["transactions"]) == ("generic_csv", "Unknown", [])
    assert issue["message"].startswith("Kunde inte identifiera bankformatet. Stödda format")
    assert "SEB" in issue["message"]

  @pytest.mark.parametrize("content", ["", "   \n  \n   "])
  def test_reads_nothing_from_an_empty_file(self, content: str) -> None:
    result = parse_bank_file(content, "empty.csv")
    assert (result["transactions"], result["date_from"], result["date_to"], result["stats"]["parsed_rows"]) == ([], None, None, 0)
    assert result["issues"]


class TestByteOrderMark:
  @pytest.mark.parametrize("content", [f"\ufeff{SEB_CSV}", f"ï»¿{SEB_PRIVAT_CSV}"])
  def test_hides_no_header(self, content: str) -> None:
    assert len(_parse(content, "seb")["transactions"]) == 3

  def test_hides_no_whole_cell_match(self) -> None:
    assert _amounts(_parse("ï»¿Datum;Text;Belopp;Saldo\n2026-01-15;SPOTIFY AB;-99,00;1000,00", "nordea_business")) == _d("-99")


TX: ParsedBankTransaction = {
  "date": "2024-01-15",
  "description": "SPOTIFY AB",
  "amount": Decimal(-99),
  "currency": "SEK",
  "balance": Decimal("12345.67"),
  "raw_line": NORDEA_ROWS[0],
}


class TestExternalId:
  def test_is_the_same_for_the_same_row(self) -> None:
    first = generate_external_id(TX, "nordea", 0)
    assert re.fullmatch(r"nordea_[0-9a-f]{16}", first)
    assert generate_external_id(TX, "nordea", 0) == first

  def test_differs_by_row_format_amount_and_description(self) -> None:
    ids = [
      generate_external_id(TX, "nordea", 0),
      generate_external_id(TX, "nordea", 1),
      generate_external_id(TX, "seb", 0),
      generate_external_id({**TX, "amount": Decimal(-100)}, "nordea", 0),
      generate_external_id({**TX, "description": "NETFLIX"}, "nordea", 0),
    ]
    assert len(set(ids)) == 5

  def test_is_the_entry_reference_of_a_camt053_row_that_has_one(self) -> None:
    assert generate_external_id({**TX, "raw_line": "REF001"}, "camt053", 0) == "camt053_REF001"
    without = {key: value for key, value in TX.items() if key != "raw_line"}
    for tx in ({**TX, "raw_line": "camt053_entry_0"}, without):
      assert re.fullmatch(r"camt053_[0-9a-f]{16}", generate_external_id(tx, "camt053", 0))


def test_file_hash_is_the_contents_sha256() -> None:
  assert generate_file_hash("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  assert re.fullmatch("[0-9a-f]{64}", generate_file_hash(NORDEA_CSV))
  assert generate_file_hash(NORDEA_CSV) == generate_file_hash(NORDEA_CSV)
  assert len({generate_file_hash(content) for content in (NORDEA_CSV, SEB_CSV, "abc", "abd")}) == 4
