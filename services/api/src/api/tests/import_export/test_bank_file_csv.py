"""Handelsbanken's, ICA Banken's and the mapped CSV (port of their cases in src/lib/import/bank-file/__tests__/
parser.test.ts; the other banks' are in test_bank_file_banks.py)."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.formats.generic_csv import parse_generic_csv
from api.sie.bank_file.formats.handelsbanken import HANDELSBANKEN_FORMAT
from api.sie.bank_file.formats.ica_banken import ICA_BANKEN_FORMAT
from api.sie.bank_file.parser import parse_bank_file, unread_rows
from api.sie.bank_file.types import BankFileParseResult, GenericCSVColumnMapping
from api.tests.import_export import parser_fakes

SHB_HEADER = "Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo"
SHB_ROWS = [
  "2024-01-15;2024-01-15;SPOTIFY AB;-99,00;12345,67",
  "2024-01-14;2024-01-14;HEMKÖP;-432,50;12444,67",
  "2024-01-13;2024-01-13;LÖNEUTBETALNING;25000,00;12877,17",
]
SHB_CSV = "\n".join([SHB_HEADER, *SHB_ROWS])
SHB_PREAMBLE = ["Kontonummer;6789 123 456 789", "Kontohavare;Andersson, Anna", "Period;2024-01-01 - 2024-01-31", ""]
ICA_CSV = "\n".join(
  [
    "Kontonamn: Lönekonto",
    "Kontonummer: 1234 567 890",
    "Saldo: 12 877,17",
    "Tillgängligt belopp: 12 877,17",
    "Period: 2024-01-01 - 2024-01-31",
    "Exporterad: 2024-02-01",
    "Datum;Text;Belopp;Saldo",
    "2024-01-15;SPOTIFY AB;-99,00;12345,67",
    "2024-01-14;ICA MAXI LINDHAGEN;-432,50;12444,67",
    "2024-01-13;LÖNEUTBETALNING;25000,00;12877,17",
  ]
)


@pytest.fixture(autouse=True)
def _ported_formats(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.leave_stubs_out(monkeypatch)


def _amounts(result: BankFileParseResult) -> list[Decimal]:
  return [tx["amount"] for tx in result["transactions"]]


def _d(*values: str) -> list[Decimal]:
  return [Decimal(value) for value in values]


class TestHandelsbanken:
  @pytest.mark.parametrize(
    "csv", [SHB_CSV, "\n".join([*SHB_PREAMBLE, SHB_HEADER, *SHB_ROWS]), "Reskontradatum;Text;Belopp;Saldo\n2024-01-15;SPOTIFY AB;-99,00;12345,67"]
  )
  def test_is_detected_by_its_header_also_below_rows_about_the_account(self, csv: str) -> None:
    assert formats.detect_file_format(csv, "kontoutdrag.csv") is HANDELSBANKEN_FORMAT

  def test_reads_amounts_balances_and_dates(self) -> None:
    result = HANDELSBANKEN_FORMAT.parse(SHB_CSV)
    assert (result["format"], result["format_name"], result["issues"]) == ("handelsbanken", "Handelsbanken", [])
    assert _amounts(result) == _d("-99", "-432.5", "25000")
    first = result["transactions"][0]
    assert (first["date"], first.get("balance"), first.get("raw_line")) == ("2024-01-15", Decimal("12345.67"), SHB_ROWS[0])

  def test_leaves_preliminary_rows_out(self) -> None:
    result = HANDELSBANKEN_FORMAT.parse("\n".join([SHB_HEADER, SHB_ROWS[0], "2024-01-14;2024-01-14;Prel kortköp CLAS OHLSON;-199,00;12444,67", SHB_ROWS[2]]))
    assert [tx["description"] for tx in result["transactions"]] == ["SPOTIFY AB", "LÖNEUTBETALNING"]
    assert (result["stats"]["skipped_rows"], result["issues"]) == (1, [])

  @pytest.mark.parametrize(
    ("header", "row", "day"),
    [
      # Booked two days after the swipe: the PSD2 feed delivers the row on the 16th.
      (SHB_HEADER, "2026-03-16;2026-03-14;KORTKÖP CLAS OHLSON;-100,00;5000,00", "2026-03-16"),
      ("Transaktionsdatum;Text;Belopp;Saldo", "2026-03-14;KORTKÖP CLAS OHLSON;-100,00;5000,00", "2026-03-14"),
    ],
  )
  def test_dates_a_row_on_the_booking_date_when_there_is_one(self, header: str, row: str, day: str) -> None:
    result = parse_bank_file(f"{header}\n{row}", "shb.csv")
    assert (result["format"], [tx["date"] for tx in result["transactions"]], result["issues"]) == ("handelsbanken", [day], [])

  def test_skips_the_rows_above_the_header(self) -> None:
    result = HANDELSBANKEN_FORMAT.parse("\n".join([*SHB_PREAMBLE, SHB_HEADER, *SHB_ROWS]))
    assert [tx["description"] for tx in result["transactions"]] == ["SPOTIFY AB", "HEMKÖP", "LÖNEUTBETALNING"]
    assert (result["issues"], result["stats"]["skipped_rows"]) == ([], 0)
    assert result.get("account") == {"iban": None, "clearing": None, "account_number": "6789 123 456 789"}

  def test_reads_a_unicode_minus(self) -> None:
    rows = ["2024-01-15;2024-01-15;SPOTIFY AB;\u2212139,00;12345,67", "2024-01-14;2024-01-14;HEMKÖP;\u22121 432,50;12444,67"]
    result = HANDELSBANKEN_FORMAT.parse("\n".join([SHB_HEADER, *rows]))
    assert (_amounts(result), result["issues"]) == (_d("-139", "-1432.5"), [])

  def test_reads_a_quoted_text_that_holds_a_semicolon(self) -> None:
    result = HANDELSBANKEN_FORMAT.parse("\n".join([SHB_HEADER, '2024-01-15;2024-01-15;"BETALNING; FAKTURA 100";-99,00;12345,67', SHB_ROWS[1]]))
    assert [tx["description"] for tx in result["transactions"]] == ["BETALNING; FAKTURA 100", "HEMKÖP"]
    assert _amounts(result) == _d("-99", "-432.5")


class TestIcaBanken:
  def test_is_detected_by_the_rows_above_its_header(self) -> None:
    assert formats.detect_file_format(ICA_CSV, "ica.csv") is ICA_BANKEN_FORMAT
    assert not ICA_BANKEN_FORMAT.detect("\n".join(ICA_CSV.split("\n")[5:]), "ica.csv")

  def test_reads_the_rows_below_the_header(self) -> None:
    result = ICA_BANKEN_FORMAT.parse(ICA_CSV)
    assert (result["format"], result["format_name"], result["issues"]) == ("ica_banken", "ICA Banken", [])
    assert [(tx["date"], tx["description"], tx["amount"], tx.get("balance")) for tx in result["transactions"]] == [
      ("2024-01-15", "SPOTIFY AB", Decimal(-99), Decimal("12345.67")),
      ("2024-01-14", "ICA MAXI LINDHAGEN", Decimal("-432.5"), Decimal("12444.67")),
      ("2024-01-13", "LÖNEUTBETALNING", Decimal(25000), Decimal("12877.17")),
    ]
    assert result.get("account") == {"iban": None, "clearing": None, "account_number": "1234 567 890"}

  def test_sums_the_rows_and_answers_their_date_range(self) -> None:
    result = ICA_BANKEN_FORMAT.parse(ICA_CSV)
    assert result["stats"] == {"total_rows": 3, "parsed_rows": 3, "skipped_rows": 0, "total_income": 25000, "total_expenses": Decimal("-531.5")}
    assert (result["date_from"], result["date_to"]) == ("2024-01-13", "2024-01-15")


def _mapping(**changes: Any) -> GenericCSVColumnMapping:
  mapping: GenericCSVColumnMapping = {
    "date": 0,
    "description": 1,
    "amount": 2,
    "delimiter": ",",
    "decimal_separator": ".",
    "skip_rows": 1,
    "date_format": "YYYY-MM-DD",
  }
  return {**mapping, **changes}  # type: ignore[typeddict-item]


UNDECIDED = "Datum,Text,Belopp\n2026-01-02,Kaffe,-45.000\n2026-01-03,Lunch,-129.000\n2026-01-04,Swish,250.000"


def _with_balance(mark: str, *cells: str) -> BankFileParseResult:
  rows = [f"2026-01-05;Text;{cell};{cell}" for cell in cells]
  return parse_generic_csv("\n".join(["Datum;Text;Belopp;Saldo", *rows]), _mapping(balance=3, delimiter=";", decimal_separator=mark))


class TestGenericCsv:
  def test_never_claims_a_file(self) -> None:
    generic = formats.get_format("generic_csv")
    assert generic is not None
    assert not generic.detect("date,description,amount\n2024-01-15,Test,-100", "test.csv")

  def test_stays_when_chosen_whatever_the_file_is(self) -> None:
    result = parse_bank_file(SHB_CSV, "nordea.csv", "generic_csv")
    assert (result["format"], result["transactions"]) == ("generic_csv", [])
    forced = parse_bank_file("2024-01-15,Some purchase,-50.00\n2024-01-16,Income,1000.00", "test.csv", "generic_csv")
    assert (forced["format"], _amounts(forced)) == ("generic_csv", _d("1000"))

  def test_reads_past_excels_separator_hint(self) -> None:
    content = "sep=;\r\nDatum;Text;Summa\r\n2026-01-15;SPOTIFY;-99,00\r\n2026-01-16;ICA;-10,50"
    result = parse_generic_csv(content, _mapping(delimiter=";", decimal_separator=","))
    assert [(tx["date"], tx["description"], tx["amount"]) for tx in result["transactions"]] == [
      ("2026-01-15", "SPOTIFY", Decimal(-99)),
      ("2026-01-16", "ICA", Decimal("-10.5")),
    ]

  def test_warns_of_a_row_too_short_for_the_mapping(self) -> None:
    result = parse_generic_csv("Date,Description,Amount\n2024-01-15,Test,-100.00\n2024-01-16,Short", _mapping())
    assert [tx["description"] for tx in result["transactions"]] == ["Test"]
    assert result["issues"] == [{"row": 3, "message": "Row has 2 columns but mapping requires column 3", "severity": "warning"}]
    outside = parse_generic_csv("A,B\nval1,val2", _mapping(amount=5))
    assert (outside["transactions"], outside["stats"]["skipped_rows"], len(outside["issues"])) == ([], 1, 1)

  def test_skips_as_many_rows_as_the_mapping_says(self) -> None:
    preamble = ["Account,12345", "Owner,Acme AB", "Period,2024-01,2024-12", "Currency,SEK", "Type,Statement", "Date,Description,Amount"]
    result = parse_generic_csv("\n".join([*preamble, "2024-01-15,SPOTIFY,-99.00", "2024-01-16,SALARY,25000.00"]), _mapping(skip_rows=6))
    assert (_amounts(result), result["issues"], result["stats"]["skipped_rows"]) == (_d("-99", "25000"), [], 0)

  @pytest.mark.parametrize(
    ("mark", "cell", "amount"),
    [
      (",", "-1 234,56", "-1234.56"),
      (",", "-1.234,56", "-1234.56"),
      (",", "1.234.567,89", "1234567.89"),
      (".", "1,234.56", "1234.56"),
      (".", "\u2212139.00", "-139"),
      (".", "349.000", "349"),
      (",", "349.000", "349000"),
      (",", "\u2014250,50", "-250.5"),
      (",", "\u201350,00", "-50"),
      (",", "1 500,50 kr", "1500.5"),
    ],
  )
  def test_reads_amount_and_balance_under_the_mapped_mark(self, mark: str, cell: str, amount: str) -> None:
    result = _with_balance(mark, cell)
    [tx] = result["transactions"]
    assert (tx["amount"], tx.get("balance"), result["issues"]) == (Decimal(amount), Decimal(amount), [])

  def test_goes_by_the_file_when_its_cells_prove_the_other_mark_and_says_so_at_three_rows(self) -> None:
    result = _with_balance(",", "12.50", "13.50", "14.50")
    assert _amounts(result) == _d("12.5", "13.5", "14.5")
    [issue] = result["issues"]
    assert (issue["row"], issue["message"]) == (0, "Decimalavgränsare verkar vara punkt (.) men komma (,) är valt. Kontrollera inställningen.")
    assert _with_balance(",", "12.50", "13.50")["issues"] == []

  def test_skips_loudly_a_cell_that_is_not_one_amount(self) -> None:
    result = _with_balance(",", "100,00-", "100,00 EUR", "200,00")
    assert (_amounts(result), result["stats"]["skipped_rows"]) == (_d("200"), 2)
    assert "Invalid amount: 100,00 EUR" in [issue["message"] for issue in result["issues"]]

  def test_names_the_rows_it_could_not_read_and_none_it_left_out_on_purpose(self) -> None:
    result = parse_generic_csv("Datum;Text;Belopp\n2024-01-15;Hyra;-1500,00\n2024-01-16;Swish;100,00 SEK\n", _mapping(delimiter=";", decimal_separator=","))
    assert unread_rows(result) == [{"row": 3, "message": "Invalid amount: 100,00 SEK", "severity": "warning"}]
    left_out: BankFileParseResult = {
      **result,
      "issues": [{"row": 2, "message": "Post 2 hoppas över.", "severity": "info"}, {"row": 0, "message": "Decimalavgränsare", "severity": "warning"}],
    }
    assert unread_rows(left_out) == []


class TestUndecidedDecimalMark:
  """ "349.000" is 349 kr or 349 000 kr, and a wrong guess moves every amount a thousand times."""

  def test_refuses_the_file_where_nobody_can_choose_and_names_the_cell(self) -> None:
    result = parse_bank_file(UNDECIDED, "fil.csv", "generic_csv")
    [issue] = result["issues"]
    assert (result["transactions"], issue["row"], issue["severity"]) == ([], 2, "error")
    assert issue["message"].startswith("Beloppet -45.000 kan betyda -45 eller -45000 beroende på decimaltecken")
    assert "Inget importerades" in issue["message"]
    assert result["stats"] == {"total_rows": 3, "parsed_rows": 0, "skipped_rows": 3, "total_income": 0, "total_expenses": 0}

  @pytest.mark.parametrize(("mark", "amounts"), [(".", ("-45", "-129", "250")), (",", ("-45000", "-129000", "250000"))])
  def test_reads_under_the_mark_a_person_chose(self, mark: str, amounts: tuple[str, ...]) -> None:
    assert _amounts(parse_generic_csv(UNDECIDED, _mapping(decimal_separator=mark))) == _d(*amounts)

  def test_one_cell_of_the_file_settles_it_in_the_amounts_or_the_balance(self) -> None:
    assert _amounts(parse_bank_file(f"{UNDECIDED}\n2026-01-05,Hyra,-1500.50", "fil.csv", "generic_csv")) == _d("-45", "-129", "250", "-1500.5")
    by_balance = parse_generic_csv("Datum,Text,Belopp,Saldo\n2026-01-02,Kaffe,-45.000,1000.50\n", _mapping(balance=3, decimal_separator=None))
    assert _amounts(by_balance) == _d("-45")

  def test_needs_no_answer_when_no_cell_reads_two_ways(self) -> None:
    result = parse_bank_file("Datum,Text,Belopp\n2026-01-02,Hyra,-1500\n2026-01-03,Swish,250\n", "fil.csv", "generic_csv")
    assert _amounts(result) == _d("-1500", "250")

  @pytest.mark.parametrize(
    ("cell", "asks"),
    [
      *((cell, True) for cell in ("349.000", "-45.000", "1.234", "1,234", "\u2212349.000", "349.000 kr")),
      *((cell, False) for cell in ("349", "1 234", "0.000", "0,000", "100,00 SEK")),
    ],
  )
  def test_any_cell_the_marks_read_as_two_amounts_asks_whatever_its_sign_or_unit(self, cell: str, asks: bool) -> None:
    result = parse_generic_csv(f"Datum;Text;Belopp\n2026-01-02;Kaffe;{cell}", _mapping(delimiter=";", decimal_separator=None))
    assert any(issue["severity"] == "error" for issue in result["issues"]) is asks

  def test_the_whole_file_is_asked_not_its_first_rows(self) -> None:
    late = "\n".join(["Datum,Text,Belopp", *["2026-01-02,Kaffe,-349.000"] * 40, "2026-01-03,Hyra,-1422.190"])
    assert _amounts(parse_generic_csv(late, _mapping(decimal_separator=None)))[-2:] == _d("-349", "-1422.19")


class TestUnrecognizedFile:
  @pytest.mark.parametrize(
    ("content", "seen"), [("Kolumn A|Kolumn B\n1|2", 'Första raden: "Kolumn A|Kolumn B".'), ("Dag;Vad;Summa\n1;2;3", "Kolumner i filen: Dag, Vad, Summa.")]
  )
  def test_names_the_supported_formats_and_what_the_file_has(self, content: str, seen: str) -> None:
    result = parse_bank_file(content, "unknown.csv")
    [issue] = result["issues"]
    assert (result["format"], result["format_name"], issue["severity"]) == ("generic_csv", "Unknown", "error")
    assert issue["message"].startswith("Kunde inte identifiera bankformatet. Stödda format")
    assert "ISO 20022 camt.053 (XML, oavsett filändelse)" in issue["message"]
    assert "CSV (manuell mappning)" not in issue["message"]
    assert seen in issue["message"]
