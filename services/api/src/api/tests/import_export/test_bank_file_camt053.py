"""camt.053 statements (the camt.053 cases of src/lib/import/bank-file/__tests__/parser.test.ts; the banks' own formats
are import_export.api.07's)."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.bank_file import formats
from api.sie.bank_file.formats.camt053 import CAMT053_FORMAT
from api.sie.bank_file.parser import generate_external_id, parse_bank_file
from api.sie.bank_file.types import BankFileParseResult, ParsedBankTransaction
from api.tests.fixtures.camt053 import CAMT053_PRETTY_WITH_REFS, CAMT053_V08_PREFIXED_MULTI_STMT, camt053_many_entries

SPOTIFY = """<Ntry>
  <BookgDt><Dt>2024-01-15</Dt></BookgDt>
  <Amt Ccy="SEK">99.00</Amt>
  <CdtDbtInd>DBIT</CdtDbtInd>
  <NtryRef>REF001</NtryRef>
  <NtryDtls><TxDtls><RmtInf><Ustrd>SPOTIFY AB</Ustrd></RmtInf></TxDtls></NtryDtls>
</Ntry>"""
SALARY = """<Ntry>
  <BookgDt><Dt>2024-01-14</Dt></BookgDt>
  <Amt Ccy="SEK">25000.00</Amt>
  <CdtDbtInd>CRDT</CdtDbtInd>
  <NtryRef>REF002</NtryRef>
  <NtryDtls><TxDtls><RmtInf><Ustrd>LÖNEUTBETALNING</Ustrd></RmtInf></TxDtls></NtryDtls>
</Ntry>"""
STRUCTURED_REFERENCE = """<Ntry>
  <BookgDt><Dt>2024-02-01</Dt></BookgDt>
  <Amt Ccy="SEK">1500.00</Amt>
  <CdtDbtInd>CRDT</CdtDbtInd>
  <NtryDtls><TxDtls><RmtInf>
    <Strd><CdtrRefInf><Ref>OCR123456789</Ref></CdtrRefInf></Strd>
    <Ustrd>Betalning faktura 1001</Ustrd>
  </RmtInf></TxDtls></NtryDtls>
</Ntry>"""


def _statement(*entries: str) -> str:
  return (
    '<?xml version="1.0" encoding="UTF-8"?>\n<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>'
    + "<Acct><Ccy>SEK</Ccy></Acct>\n"
    + "\n".join(entries)
    + "\n</Stmt></BkToCstmrStmt></Document>"
  )


def _withdrawal(day: str) -> str:
  return f'<Ntry><NtryRef>1</NtryRef><Amt Ccy="SEK">99.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts>BOOK</Sts><BookgDt>{day}</BookgDt></Ntry>'


XML = _statement(SPOTIFY, SALARY)


def _stated(tx: ParsedBankTransaction, **expected: Any) -> None:
  assert {key: tx.get(key) for key in expected} == expected


class TestDetection:
  @pytest.mark.parametrize("filename", ["statement.xml", "statement.txt", "statement.csv", "statement.053", "statement"])
  def test_by_content_whatever_the_extension(self, filename: str) -> None:
    assert formats.detect_file_format(XML, filename) is CAMT053_FORMAT

  def test_by_the_root_element_alone(self) -> None:
    assert formats.detect_file_format('<?xml version="1.0"?><Document><BkToCstmrStmt></BkToCstmrStmt></Document>', "data.xml") is CAMT053_FORMAT

  def test_does_not_claim_a_csv_that_mentions_camt053_in_a_description(self) -> None:
    csv = "Bokföringsdatum;Verifikationsnummer;Text/mottagare;Belopp\n2024-01-15;123;camt.053 BkToCstmrStmt;-99,00"
    assert not CAMT053_FORMAT.detect(csv, "export.csv")

  def test_comes_before_the_banks_own_formats_and_generic_csv_last(self) -> None:
    ids = [f.id for f in formats.get_all_formats()]
    assert (ids[0], ids[-1], len(set(ids))) == ("camt053", "generic_csv", 15)
    assert ids.index("mynt") < ids.index("lansforsakringar")
    assert all((found := formats.get_format(i)) is not None and found.id == i for i in ids)


class TestParse:
  def test_reads_credit_and_debit_entries(self) -> None:
    result = parse_bank_file(XML, "statement.xml")
    assert (result["format"], result["format_name"], result["issues"]) == ("camt053", "ISO 20022 camt.053", [])
    debit, credit = result["transactions"]
    # The entry reference is the external id's input.
    _stated(debit, description="SPOTIFY AB", amount=Decimal(-99), currency="SEK", raw_line="2024-01-15_REF001")
    _stated(credit, description="LÖNEUTBETALNING", amount=Decimal(25000), currency="SEK", raw_line="2024-01-14_REF002")

  def test_sums_the_rows_and_answers_their_date_range(self) -> None:
    result = parse_bank_file(XML, "statement.xml")
    assert result["stats"] == {"total_rows": 2, "parsed_rows": 2, "skipped_rows": 0, "total_income": 25000, "total_expenses": -99}
    assert (result["date_from"], result["date_to"]) == ("2024-01-14", "2024-01-15")

  def test_reads_the_ocr_from_the_structured_remittance(self) -> None:
    [tx] = parse_bank_file(_statement(STRUCTURED_REFERENCE), "statement.xml")["transactions"]
    assert tx.get("reference") == "OCR123456789"

  def test_reads_the_ocr_in_a_pretty_printed_file_past_refs(self) -> None:
    transactions = parse_bank_file(CAMT053_PRETTY_WITH_REFS, "statement.xml")["transactions"]
    assert [tx.get("reference") for tx in transactions] == ["1001000000017", None]

  def test_keeps_the_value_date_ids_counterparty_iban_and_transaction_code(self) -> None:
    incoming, outgoing = parse_bank_file(CAMT053_PRETTY_WITH_REFS, "statement.xml")["transactions"]
    _stated(
      incoming,
      date="2025-03-10",
      value_date="2025-03-11",
      provider_transaction_id="ACSR-1",
      end_to_end_id="E2E-INCOMING-1",
      counterparty="Kund AB",
      counterparty_iban="SE4550000000058398257466",
      bank_transaction_code="PMNT-RCDT-DMCT",
      raw_line="2025-03-10_ACSR-1_NTRY-1",
    )
    # NOTPROVIDED is the ISO placeholder, not an id.
    _stated(outgoing, counterparty="Leverantör AB", end_to_end_id=None, counterparty_iban=None, bank_transaction_code=None, provider_transaction_id="ACSR-2")

  def test_says_so_when_there_is_no_entry(self) -> None:
    result = parse_bank_file(_statement(), "empty.xml")
    assert (result["format"], result["transactions"]) == ("camt053", [])
    assert result["issues"] == [{"row": 0, "message": "Inga transaktioner (<Ntry>) hittades i camt.053-filen.", "severity": "error"}]

  def test_names_the_account_only_where_every_statement_is_for_the_same(self) -> None:
    identity = {"iban": "SE3550000000054910000003", "clearing": None, "account_number": None}
    assert parse_bank_file(CAMT053_PRETTY_WITH_REFS, "statement.xml").get("account") == identity
    # A SEK and a EUR account in one file.
    assert parse_bank_file(CAMT053_V08_PREFIXED_MULTI_STMT, "statement.xml").get("account") is None

  def test_does_not_take_an_account_inside_an_entry_for_the_statements(self) -> None:
    entry = SPOTIFY.replace("<TxDtls>", "<TxDtls><Acct><Id><IBAN>SE3550000000054910000003</IBAN></Id></Acct>")
    xml = _statement(entry).replace("<Acct><Ccy>SEK</Ccy></Acct>", "")
    assert parse_bank_file(xml, "statement.xml").get("account") is None


class TestAsOtherSystemsSaveIt:
  """crm#1160: a BOM, ns2: prefixes, version .001.08, two statements, saved as .txt."""

  @pytest.fixture
  def result(self) -> BankFileParseResult:
    return parse_bank_file(CAMT053_V08_PREFIXED_MULTI_STMT, "kontoutdrag-2026-01.txt")

  def test_is_detected(self, result: BankFileParseResult) -> None:
    assert result["format"] == "camt053"

  def test_reads_every_booked_entry_of_both_statements_and_skips_the_pending_one(self, result: BankFileParseResult) -> None:
    assert [tx.get("provider_transaction_id") for tx in result["transactions"]] == ["ACSR-0001", "ACSR-0002", "ACSR-0004", "ACSR-0005"]
    assert result["issues"] == [{"row": 3, "message": "Post 3 är inte bokförd (PDNG) och hoppas över.", "severity": "info"}]
    stats = result["stats"]
    assert (stats["total_rows"], stats["parsed_rows"], stats["skipped_rows"], stats["total_income"]) == (5, 4, 1, 4500)

  def test_reads_amounts_dates_currencies_and_payment_details_under_the_prefix(self, result: BankFileParseResult) -> None:
    ocr, _, card, eur = result["transactions"]
    _stated(
      ocr,
      date="2026-01-02",
      value_date="2026-01-02",
      amount=Decimal(1500),
      currency="SEK",
      description="Inbetalning faktura 2001",
      reference="2001000000013",
      end_to_end_id="E2E-0001",
      counterparty="Kund & Partner AB",
      counterparty_iban="SE0000000000000000000002",
      bank_transaction_code="PMNT-RCDT-DMCT",
    )
    _stated(card, date="2026-01-05", amount=Decimal("-249.5"), description="Kortköp Kontorsvaror", reference=None)
    _stated(
      eur,
      amount=Decimal(-100),
      currency="EUR",
      description="Licens januari",
      counterparty="Leverantör GmbH",
      counterparty_iban="DE00000000000000000004",
    )

  def test_keeps_a_deposit_batch_as_one_row_without_one_payer_or_ocr(self, result: BankFileParseResult) -> None:
    _stated(
      result["transactions"][1],
      date="2026-01-03",
      amount=Decimal(3000),
      description="Samlingspost, 3 betalningar",
      reference=None,
      counterparty=None,
      end_to_end_id=None,
      counterparty_iban=None,
    )

  @pytest.mark.parametrize(
    ("booked", "day"),
    [
      ("2026-08-31T22:01:00Z", "2026-09-01"),
      ("2026-09-01T00:01:00+02:00", "2026-09-01"),
      ("2026-09-01T00:01:00", "2026-09-01"),
      ("2026-11-15T23:30:00Z", "2026-11-16"),
    ],
  )
  def test_dates_an_instant_on_the_swedish_day_it_fell_on_and_a_local_time_as_written(self, booked: str, day: str) -> None:
    [tx] = parse_bank_file(_statement(_withdrawal(f"<DtTm>{booked}</DtTm>")), "statement.xml")["transactions"]
    assert tx["date"] == day

  def test_keeps_the_entry_numbers_of_two_monthly_files_apart_and_dedups_a_reimport(self, result: BankFileParseResult) -> None:
    def external_id(day: str) -> str:
      [tx] = parse_bank_file(_statement(_withdrawal(f"<Dt>{day}</Dt>")), "statement.xml")["transactions"]
      return generate_external_id(tx, "camt053", 0)

    assert generate_external_id(result["transactions"][0], "camt053", 0) == "camt053_2026-01-02_ACSR-0001"
    assert [external_id(day) for day in ("2026-01-31", "2026-02-28", "2026-01-31")] == [
      "camt053_2026-01-31_1",
      "camt053_2026-02-28_1",
      "camt053_2026-01-31_1",
    ]

  def test_reads_a_long_statement(self) -> None:
    result = parse_bank_file(camt053_many_entries(194), "statement.xml")
    assert (len(result["transactions"]), result["issues"], result["date_from"]) == (194, [], "2026-01-01")
    _stated(result["transactions"][1], amount=Decimal("-101.25"), raw_line="2026-01-02_REF-1")

  def test_strips_a_mark_read_as_latin_1(self) -> None:
    result = parse_bank_file("ï»¿" + camt053_many_entries(2), "statement")
    assert (result["format"], len(result["transactions"])) == ("camt053", 2)
