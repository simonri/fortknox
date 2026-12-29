"""The statement's own account, read from the file (crm#1204; port of
src/lib/import/bank-file/__tests__/account-identity.test.ts): the helpers, and what each format that prints one returns."""

import pytest
from api.sie.bank_file.account_identity import account_identity, preamble_account_identity, shared_account_identity
from api.sie.bank_file.parser import parse_bank_file
from api.sie.bank_file.types import BankFileAccountIdentity, BankFileFormatId
from api.tests.fixtures.camt053 import CAMT053_PRETTY_WITH_REFS, CAMT053_V08_PREFIXED_MULTI_STMT

IBAN = "SE3550000000054910000003"
PRINTED: BankFileAccountIdentity = {"iban": None, "clearing": "8327-9", "account_number": "123 456 789-0"}
HANDELSBANKEN = "Reskontradatum;Transaktionsdatum;Text;Belopp;Saldo\n2024-01-15;2024-01-15;SPOTIFY AB;-99,00;12345,67"


class TestAccountIdentity:
  def test_normalizes_an_iban_and_drops_one_that_is_not_an_iban(self) -> None:
    assert account_identity(iban="se35 5000 0000 0549 1000 0003") == {"iban": IBAN, "clearing": None, "account_number": None}
    assert account_identity(iban="not an iban") is None

  def test_keeps_a_printed_clearing_and_account_number_as_printed(self) -> None:
    assert account_identity(clearing=" 8327-9 ", account_number="123 456 789-0") == PRINTED

  def test_reads_a_printed_value_shaped_like_an_iban_as_the_iban(self) -> None:
    identity = account_identity(account_number="SE35 5000 0000 0549 1000 0003")
    assert identity is not None
    assert identity["iban"] == IBAN

  def test_names_nothing_with_too_few_digits_or_nothing_at_all(self) -> None:
    assert account_identity(clearing="8327", account_number="12") is None
    assert account_identity(account_number="") is None
    assert account_identity() is None


class TestSharedAccountIdentity:
  def test_returns_the_account_every_part_names_compared_by_digits(self) -> None:
    assert shared_account_identity([PRINTED, {"iban": None, "clearing": "83279", "account_number": "1234567890"}]) == PRINTED

  def test_returns_none_when_one_part_names_another_account_or_none(self) -> None:
    assert shared_account_identity([PRINTED, {"iban": None, "clearing": "8327-9", "account_number": "9876543210"}]) is None
    assert shared_account_identity([PRINTED, None]) is None
    assert shared_account_identity([]) is None


class TestPreambleAccountIdentity:
  @pytest.mark.parametrize(
    ("line", "number"),
    [
      ("Kontonummer;6789 123 456 789", "6789 123 456 789"),
      ("Kontonummer: 1234 567 890", "1234 567 890"),
      ('"Kontonummer","9750-8770139"', "9750-8770139"),
    ],
  )
  def test_reads_the_kontonummer_line_above_the_header_in_any_delimiter(self, line: str, number: str) -> None:
    identity = preamble_account_identity([line, "Datum;Belopp"], 1)
    assert identity is not None
    assert identity["account_number"] == number

  def test_never_reads_the_header_or_a_transaction_row(self) -> None:
    assert preamble_account_identity(["Datum;Text", "Kontonummer;6789 123 456 789"], 0) is None
    assert preamble_account_identity(["Kontonamn: Lönekonto", "Datum;Text"], 1) is None


class TestTheStatementAccount:
  def test_swedbank_the_clearing_and_account_columns_every_row_shares(self) -> None:
    content = "\n".join(
      [
        "* Transaktionsrapport Period 2024-01-01 2024-01-31",
        "Radnr,Clnr,Kontonr,Produkt,Valuta,Bokfdag,Transdag,Valutadag,Referens,Text,Belopp,Saldo",
        "1,8327-9,123 456 789-0,Företagskonto,SEK,2024-01-15,2024-01-15,2024-01-15,SPOTIFY,Kortköp,-99.00,12345.67",
        "2,8327-9,123 456 789-0,Företagskonto,SEK,2024-01-14,2024-01-14,2024-01-14,ICA,Kortköp,-432.50,12444.67",
      ]
    )
    result = parse_bank_file(content, "swedbank.csv")
    assert (result["format"], result.get("account")) == ("swedbank", PRINTED)

  def test_swedbank_no_single_account_when_the_rows_belong_to_two(self) -> None:
    content = "\n".join(
      [
        "Clearingnummer,Kontonummer,Datum,Text,Belopp,Saldo",
        "8123,12345678,2024-01-15,SPOTIFY AB,-99.00,12345.67",
        "8123,87654321,2024-01-14,ICA MAXI,-432.50,12444.67",
      ]
    )
    result = parse_bank_file(content, "swedbank.csv")
    assert (result["format"], len(result["transactions"]), result.get("account")) == ("swedbank", 2, None)

  def test_camt053_the_iban_of_the_statement_never_a_counterparty_account(self) -> None:
    result = parse_bank_file(CAMT053_PRETTY_WITH_REFS, "statement.xml")
    assert (result["format"], result.get("account")) == ("camt053", {"iban": IBAN, "clearing": None, "account_number": None})

  def test_camt053_no_single_account_when_the_statements_are_for_two(self) -> None:
    result = parse_bank_file(CAMT053_V08_PREFIXED_MULTI_STMT, "kontoutdrag.txt")
    assert (result["format"], result.get("account")) == ("camt053", None)

  def test_camt053_a_domestic_number(self) -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>
<Acct><Id><Othr><Id>83279-1234567890</Id></Othr></Id><Ccy>SEK</Ccy></Acct>
<Ntry><BookgDt><Dt>2024-01-15</Dt></BookgDt><Amt Ccy="SEK">99.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><NtryRef>R1</NtryRef></Ntry>
</Stmt></BkToCstmrStmt></Document>"""
    assert parse_bank_file(xml, "statement.xml").get("account") == {"iban": None, "clearing": None, "account_number": "83279-1234567890"}

  @pytest.mark.parametrize(
    ("bank", "content", "number"),
    [
      ("handelsbanken", f"Kontonummer;6789 123 456 789\nKontohavare;Testbolaget AB\n\n{HANDELSBANKEN}", "6789 123 456 789"),
      (
        "ica_banken",
        "Kontonamn: Lönekonto\nKontonummer: 9271 123 45 67\nSaldo: 12 877,17\nDatum;Text;Belopp;Saldo\n2024-01-15;SPOTIFY AB;-99,00;12345,67",
        "9271 123 45 67",
      ),
      (
        "northmill",
        'Kontonummer,9750-8770139\nSaldo,"100,00",SEK\n\nBokföringsdag,Beskrivning,Belopp,Saldo,Valuta\n2026-04-01,Månadsavgift,"\u2212139,00","100,00",SEK',
        "9750-8770139",
      ),
    ],
  )
  def test_the_kontonummer_preamble_line(self, bank: BankFileFormatId, content: str, number: str) -> None:
    result = parse_bank_file(content, "kontoutdrag.csv")
    account = result.get("account")
    assert account is not None
    assert (result["format"], account["account_number"]) == (bank, number)

  def test_a_format_that_prints_no_account_has_none(self) -> None:
    result = parse_bank_file(HANDELSBANKEN, "kontoutdrag.csv")
    assert (result["format"], result.get("account")) == ("handelsbanken", None)
