"""Länsförsäkringar's files in the shapes a customer uploads (port of src/lib/import/bank-file/__tests__/
lansforsakringar.test.ts and the bank's cases in parser.test.ts): the bank's own CSV, its monthly Excel kontoutdrag as text
(crm#1236), and that file saved as CSV by a spreadsheet."""

from decimal import Decimal

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.formats.lansforsakringar import LANSFORSAKRINGAR_FORMAT, parse_lansforsakringar_amount
from api.sie.bank_file.parser import parse_bank_file
from api.tests.import_export import parser_fakes

HEADER = "Bokföringsdag;Transaktionsdag;Text;Belopp"
SWEDISH_EXCEL_CSV = "\r\n".join(
  [
    "Bokföringsdag;Transaktionsdag;Transaktionstyp;Meddelande;Belopp;Saldo",
    "2025-10-03;2025-10-01;Kortköp;ICA NÄRA TESTBY;-500;19500",
    "2025-10-06;2025-10-06;Insättning;Kund AB faktura 1001;25000;44500",
    "2025-10-15;2025-10-15;Bankgirobetalning;Leverantör AB;-1234,5;43265,5",
  ]
)
ACCOUNT_BLOCK_CSV = "\n".join(
  [
    '"Kontonummer";"Kontonamn";"";"Saldo";"Tillgängligt belopp"',
    '"90230000000";"Företagskonto";"";"54 000,00";"54 000,00"',
    "",
    '"Bokföringsdatum";"Transaktionsdatum";"Transaktionstyp";"Meddelande";"Belopp"',
    '"2025-04-28";"2025-04-26";"Kortköp";"SPOTIFY";"-99,00"',
    '"2025-04-25";"2025-04-25";"Överföring";"Kund AB";"3 000,00"',
  ]
)
LF_ROWS = [
  '"2024-01-15";"2024-01-15";"Kortköp";"SPOTIFY AB";"-99,00";"12 345,67"',
  '"2024-01-14";"2024-01-14";"Kortköp";"ICA MAXI";"-432,50";"12 444,67"',
  '"2024-01-13";"2024-01-13";"Insättning";"LÖNEUTBETALNING";"25 000,00";"12 877,17"',
]
LF_CSV = "\n".join(['"Datum";"Bokföringsdag";"Typ";"Text";"Belopp";"Saldo"', *LF_ROWS])
LF_CSV_NO_HEADER = "\n".join(LF_ROWS[:2])
UNRELATED = "Kontoutdrag oktober 2025\nDag;Vad;Summa kronor\n3 okt;ICA;-500"


@pytest.fixture(autouse=True)
def _ported_formats(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.leave_stubs_out(monkeypatch)


def _detected(content: str) -> str | None:
  found = formats.detect_file_format(content, "lf.csv")
  return found.id if found else None


def _rows(content: str) -> list[tuple[str, str, Decimal]]:
  result = parse_bank_file(content, "lf.csv")
  assert result["format"] == "lansforsakringar"
  return [(tx["date"], tx["description"], tx["amount"]) for tx in result["transactions"]]


def _amounts(content: str) -> list[Decimal]:
  return [amount for _, _, amount in _rows(content)]


def _d(*values: str) -> list[Decimal]:
  return [Decimal(value) for value in values]


class TestTheOriginalLayout:
  def test_reads_amounts_balances_totals_and_dates(self) -> None:
    assert _detected(LF_CSV) == "lansforsakringar"
    result = parse_bank_file(LF_CSV, "lf.csv")
    assert (result["format_name"], result["issues"]) == ("Länsförsäkringar", [])
    assert [(tx["date"], tx["description"], tx["amount"], tx.get("balance")) for tx in result["transactions"]] == [
      ("2024-01-15", "SPOTIFY AB", Decimal(-99), Decimal("12345.67")),
      ("2024-01-14", "ICA MAXI", Decimal("-432.5"), Decimal("12444.67")),
      ("2024-01-13", "LÖNEUTBETALNING", Decimal(25000), Decimal("12877.17")),
    ]
    assert result["stats"] == {"total_rows": 3, "parsed_rows": 3, "skipped_rows": 0, "total_income": 25000, "total_expenses": Decimal("-531.5")}
    assert (result["date_from"], result["date_to"]) == ("2024-01-13", "2024-01-15")

  def test_dates_a_row_on_the_booking_date_as_the_psd2_feed_does(self) -> None:
    csv = '"Datum";"Bokföringsdag";"Typ";"Text";"Belopp";"Saldo"\n"2026-03-14";"2026-03-16";"Kortköp";"CLAS OHLSON";"-100,00";"5 000,00"'
    assert _rows(csv) == [("2026-03-16", "CLAS OHLSON", Decimal(-100))]


class TestTheConvertedCsv:
  """What a spreadsheet writes: no quotes, whole amounts without decimals."""

  def test_is_detected_and_read_without_the_heading(self) -> None:
    assert _detected(SWEDISH_EXCEL_CSV) == "lansforsakringar"
    assert _rows(SWEDISH_EXCEL_CSV) == [
      ("2025-10-03", "ICA NÄRA TESTBY", Decimal(-500)),
      ("2025-10-06", "Kund AB faktura 1001", Decimal(25000)),
      ("2025-10-15", "Leverantör AB", Decimal("-1234.5")),
    ]

  def test_reads_past_the_heading_and_the_empty_row_excel_leaves(self) -> None:
    with_heading = f"Kontoutdrag oktober 2025;;;;;\r\n;;;;;\r\n{SWEDISH_EXCEL_CSV}"
    assert _detected(with_heading) == "lansforsakringar"
    result = parse_bank_file(with_heading, "oktober.csv")
    assert (len(result["transactions"]), result["issues"]) == (3, [])

  def test_reads_it_with_a_byte_order_mark(self) -> None:
    assert len(_rows(f"\ufeff{SWEDISH_EXCEL_CSV}")) == 3

  def test_reads_the_commas_and_the_month_first_dates_of_an_english_spreadsheet(self) -> None:
    csv = "\n".join(
      [
        "Bokföringsdag,Transaktionsdag,Transaktionstyp,Meddelande,Belopp,Saldo",
        '10/3/2025,10/1/2025,Kortköp,"ICA NÄRA, TESTBY",-1234.5,18765.5',
        "10/16/2025,10/16/2025,Insättning,Kund AB,25000,43765.5",
      ]
    )
    assert _detected(csv) == "lansforsakringar"
    assert _rows(csv) == [("2025-10-03", "ICA NÄRA, TESTBY", Decimal("-1234.5")), ("2025-10-16", "Kund AB", Decimal(25000))]

  def test_reads_slash_dates_day_first_otherwise(self) -> None:
    rows = _rows(f"{HEADER}\n03/10/2025;01/10/2025;ICA;-10,00\n16/10/2025;16/10/2025;Kund AB;100,00")
    assert [day for day, _, _ in rows] == ["2025-10-03", "2025-10-16"]

  def test_reads_nonbreaking_spaces_parentheses_and_a_trailing_minus(self) -> None:
    cells = ["-1\u00a0234,56", "(2 000,00)", "300,00-", "\u22125,5", "12 500 kr"]
    csv = "\n".join([HEADER, *(f"2025-10-0{day};2025-10-0{day};A;{cell}" for day, cell in enumerate(cells, 3))])
    assert _amounts(csv) == _d("-1234.56", "-2000", "-300", "-5.5", "12500")


class TestTheBanksOwnCsv:
  def test_is_not_handelsbankens_despite_its_transaktionsdatum(self) -> None:
    assert _detected(ACCOUNT_BLOCK_CSV) == "lansforsakringar"

  def test_reads_the_booking_date_and_the_message_below_the_account_block(self) -> None:
    assert parse_bank_file(ACCOUNT_BLOCK_CSV, "Konto.csv")["issues"] == []
    assert _rows(ACCOUNT_BLOCK_CSV) == [("2025-04-28", "SPOTIFY", Decimal(-99)), ("2025-04-25", "Kund AB", Decimal(3000))]

  def test_describes_a_row_without_a_message_by_its_type(self) -> None:
    csv = (
      '"Bokföringsdag";"Transaktionsdag";"Transaktionstyp";"Meddelande";"Belopp";"Saldo"\n'
      + '"2025-04-28";"2025-04-28";"Swishbetalning";"";"-150,00";"1 000,00"'
    )
    assert _rows(csv) == [("2025-04-28", "Swishbetalning", Decimal(-150))]

  def test_takes_an_amount_split_into_insattning_and_uttag(self) -> None:
    csv = "\n".join(
      [
        "Bokföringsdag;Transaktionsdag;Text;Insättning;Uttag;Saldo",
        "2025-10-03;2025-10-03;Kund AB;1 000,00;;11 000,00",
        "2025-10-04;2025-10-04;Hyra;;5 000,00;6 000,00",
      ]
    )
    assert _detected(csv) == "lansforsakringar"
    assert _amounts(csv) == _d("1000", "-5000")

  def test_passes_headings_headers_and_balances_silently_and_warns_of_a_broken_row(self) -> None:
    csv = "\n".join(
      [
        f"{HEADER};Saldo",
        "2025-09-30;2025-09-30;Kund AB;100,00;1 100,00",
        "Oktober 2025",
        HEADER,
        ";;Ingående saldo;;1 100,00",
        "2025-10-02;2025-10-02;ICA;-50,00;1 050,00",
        ";;Summa;50,00;",
        "2025-13-40;2025-10-03;Trasig rad;-1,00;1 049,00",
      ]
    )
    result = parse_bank_file(csv, "k.csv")
    assert [tx["description"] for tx in result["transactions"]] == ["Kund AB", "ICA"]
    assert result["issues"] == [{"row": 8, "message": "Ogiltigt datum: 2025-13-40", "severity": "warning"}]
    assert result["stats"]["skipped_rows"] == 1


class TestWithoutAHeader:
  def test_reads_the_rows_by_position(self) -> None:
    assert _detected(LF_CSV_NO_HEADER) == "lansforsakringar"
    assert _amounts(LF_CSV_NO_HEADER) == _d("-99", "-432.5")

  @pytest.mark.parametrize("leading", ['"2025-04-28";"2025-04-26"', '"2025-04-26";"2025-04-28"'])
  def test_takes_the_later_of_the_two_dates_whichever_column_it_is(self, leading: str) -> None:
    csv = f'{leading};"Kortköp";"SPOTIFY";"-99,00"\n"2025-04-25";"2025-04-25";"Överföring";"Kund AB";"3 000,00"'
    assert _rows(csv)[0][0] == "2025-04-28"

  def test_agrees_with_the_header_on_the_booking_date(self) -> None:
    csv = '"2026-03-14";"2026-03-16";"Kortköp";"CLAS OHLSON";"-100,00";"5 000,00"\n"2026-03-11";"2026-03-12";"Kortköp";"ICA MAXI";"-432,50";"5 100,00"'
    assert [day for day, _, _ in _rows(csv)] == ["2026-03-16", "2026-03-12"]

  @pytest.mark.parametrize(
    ("csv", "amounts"),
    [
      ('"2025-04-28";"2025-04-28";"Kortköp";"SPOTIFY";"\u221299,00"\n"2025-04-25";"2025-04-25";"Insättning";"Kund AB";"+3 000,00"', ("-99", "3000")),
      ("2025-04-28,2025-04-28,Kortköp,SPOTIFY,-99\n2025-04-25,2025-04-25,Överföring,Kund AB,3000", ("-99", "3000")),
    ],
  )
  def test_detects_signs_and_whole_amounts_a_spreadsheet_writes(self, csv: str, amounts: tuple[str, ...]) -> None:
    assert _detected(csv) == "lansforsakringar"
    assert _amounts(csv) == _d(*amounts)

  def test_does_not_claim_two_dates_without_an_amount_fifth(self) -> None:
    assert _detected('"2024-01-15";"2024-01-15";"Typ";"Text";"not-a-number"') is None


class TestUnrecognizedColumns:
  def test_says_which_columns_the_file_has_and_which_it_needs(self) -> None:
    result = LANSFORSAKRINGAR_FORMAT.parse(UNRELATED)
    assert result["transactions"] == []
    assert result.get("unrecognized_columns") == {
      "found": ["Dag", "Vad", "Summa kronor"],
      "expected": {
        "date": ["Bokföringsdag", "Bokföringsdatum", "Transaktionsdatum", "Datum"],
        "amount": ["Belopp", "Insättning + Uttag"],
        "optional": ["Text", "Meddelande", "Saldo"],
      },
    }
    [issue] = result["issues"]
    assert issue["severity"] == "error"
    assert issue["message"] == (
      "Filens kolumner kändes inte igen som en export från Länsförsäkringar. "
      + "Kolumner i filen: Dag, Vad, Summa kronor. "
      + "Filen behöver en datumkolumn (Bokföringsdag, Bokföringsdatum, Transaktionsdatum eller Datum) "
      + "och en beloppskolumn (Belopp eller Insättning + Uttag). Text, Meddelande och Saldo läses om de finns."
    )

  def test_answers_the_report_when_the_bank_was_chosen(self) -> None:
    result = parse_bank_file(UNRELATED, "k.csv", "lansforsakringar")
    assert result["format"] == "lansforsakringar"
    assert result.get("unrecognized_columns", {}).get("found") == ["Dag", "Vad", "Summa kronor"]

  def test_names_the_columns_past_a_heading_when_no_format_matches(self) -> None:
    assert not LANSFORSAKRINGAR_FORMAT.detect(UNRELATED, "k.csv")
    message = parse_bank_file(UNRELATED, "k.csv")["issues"][0]["message"]
    assert "Kolumner i filen: Dag, Vad, Summa kronor." in message
    assert "En bankfil behöver minst en datumkolumn och en beloppskolumn." in message


class TestOtherBanksFiles:
  @pytest.mark.parametrize(
    ("bank", "csv"),
    [
      ("handelsbanken", "Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo\n2024-01-15;2024-01-15;SPOTIFY;-99,00;100,00"),
      ("seb", "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo\n2024-01-15;2024-01-15;1;SPOTIFY;-99,00;100,00"),
      ("nordea_business", "Bokföringsdatum;Valutadatum;Text;Belopp;Saldo\n2024-01-15;2024-01-15;SPOTIFY;-99,00;100,00"),
      (
        "ica_banken",
        "Kontonamn: Lönekonto\nKontonummer: 1234 567 890\nSaldo: 1,00\nDatum;Text;Typ;Budgetgrupp;Belopp;Saldo\n"
        + "2024-01-15;SPOTIFY;Korttransaktion;Övrigt;-99,00;100,00",
      ),
    ],
  )
  def test_stay_theirs(self, bank: str, csv: str) -> None:
    assert _detected(csv) == bank

  def test_a_header_with_a_text_column_is_not_nordea_foretags(self) -> None:
    assert _detected("Bokföringsdag;Transaktionsdag;Typ;Text;Belopp;Saldo\n2025-10-03;2025-10-01;Kortköp;ICA;-1,00;1,00") == "lansforsakringar"


@pytest.mark.parametrize(
  ("raw", "amount"),
  [
    ("-1 234,56", "-1234.56"),
    ("1234.5", "1234.5"),
    ("-500", "-500"),
    ("(99,00)", "-99"),
    ("99,00-", "-99"),
    ("\u2212 1 000,00 kr", "-1000"),
    ("", None),
    ("Belopp", None),
  ],
)
def test_parse_lansforsakringar_amount(raw: str, amount: str | None) -> None:
  assert parse_lansforsakringar_amount(raw) == (None if amount is None else Decimal(amount))
