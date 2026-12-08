"""Parity of the test fixtures platform.knowledge.03 ported into api.tests.fixtures (camt053, mail_html, report_books,
representative_companies, streamed_xlsx, full_raw_transaction, engine_input) with Accounted's tests/ helpers
(docs/port/tools/parity/record_platform_test_fixtures.py). Accounted has no tests of its own for them; these pin the
contracts other modules' tests rely on."""

import hashlib
import io
import struct
import zipfile
from decimal import Decimal
from typing import Any, get_type_hints

import pytest
from api.common.shared_types import RawTransaction
from api.tests.fixtures import bank_row_shapes, camt053, engine_input, kontantmetod_carry, mail_html
from api.tests.fixtures.damaged_xlsx import damaged_xlsx
from api.tests.fixtures.full_raw_transaction import full_raw_transaction
from api.tests.fixtures.report_books import report_books
from api.tests.fixtures.representative_companies import REPRESENTATIVE_COMPANIES, RepresentativeCompany, representative_company_tables
from api.tests.fixtures.streamed_xlsx import HANDELSBANKEN_XLSX_ROWS, XlsxSheet, column_name, streamed_xlsx, xlsx_parts
from api.tests.parity.conftest import UNDEFINED, parity_diff
from api.tests.port_manifest import behind_pin

ENTITLEMENT_KEYS_AT_PIN = behind_pin("files", "src/lib/entitlements/keys.ts", "PAID_CAPABILITIES gains collections and signing")


class TestFixtureStrings:
  def test_camt053_and_mail_html_strings_are_accounteds(self, parity_fixture) -> None:
    expected = parity_fixture("platform/test_fixture_strings.expected.json.gz").cases[0].result
    ported = {name: getattr(camt053, name, None) or getattr(mail_html, name) for name in expected["strings"]}
    got = {name: {"length": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()} for name, text in ported.items()}
    assert parity_diff(got, expected["strings"]) == []

  def test_mail_html_fixtures_list_every_mail_in_order(self, parity_fixture) -> None:
    expected = parity_fixture("platform/test_fixture_strings.expected.json.gz").cases[0].result["mailFixtureNames"]
    assert [[label, hashlib.sha256(html.encode()).hexdigest()] for label, html in mail_html.MAIL_HTML_FIXTURES] == expected

  def test_camt053_many_entries_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(camt053.camt053_many_entries, parity_fixture("platform/camt053_many_entries.expected.json.gz"))


class TestReportBooks:
  def test_rows_match_ts_per_form(self, parity_fixture, assert_parity) -> None:
    def call(form: str, options: dict[str, Any] | None = None) -> Any:
      return report_books(form, prior_year_vouchers=(options or {}).get("priorYearVouchers", 0))  # type: ignore[arg-type]

    assert_parity(call, parity_fixture("platform/report_books.expected.json.gz"))

  @pytest.mark.parametrize("form", ["aktiebolag", "enskild_firma", "ekonomisk_forening"])
  def test_every_entry_balances(self, form: str) -> None:
    books = report_books(form, prior_year_vouchers=2)  # type: ignore[arg-type]
    for entry in books["journal_entries"]:
      lines = [line for line in books["journal_entry_lines"] if line["journal_entry_id"] == entry["id"]]
      assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines) > 0
      assert all(isinstance(line["debit_amount"], Decimal) for line in lines)


class TestStreamedXlsx:
  @staticmethod
  def _sheet(arg: dict[str, Any]) -> XlsxSheet:
    return XlsxSheet(rows=arg["rows"], merges=arg.get("merges", []), trailing_empty_rows=arg.get("trailingEmptyRows", 0))

  @staticmethod
  def _parts(zipped: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(zipped)) as z:
      return {info.filename: z.read(info) for info in z.infolist()}

  def test_stored_workbooks_are_accounteds_byte_for_byte(self, parity_fixture) -> None:
    fixture = parity_fixture("platform/streamed_xlsx.expected.json.gz")
    stored = [case for case in fixture.cases if not (len(case.args) > 1 and case.args[1].get("deflate"))]
    assert len(stored) == 6
    for case in stored:
      options = case.args[1] if len(case.args) > 1 else {}
      got = streamed_xlsx(self._sheet(case.args[0]), descriptor_signature=options.get("descriptorSignature", True))
      assert got.hex() == case.result

  def test_deflated_workbooks_hold_accounteds_parts(self, parity_fixture) -> None:
    # Node's bundled zlib need not deflate to the same bytes as CPython's, so the parts are compared inflated.
    fixture = parity_fixture("platform/streamed_xlsx.expected.json.gz")
    deflated = [case for case in fixture.cases if len(case.args) > 1 and case.args[1].get("deflate")]
    assert len(deflated) == 2
    for case in deflated:
      options = case.args[1]
      got = streamed_xlsx(self._sheet(case.args[0]), deflate=True, descriptor_signature=options.get("descriptorSignature", True))
      assert self._parts(got) == self._parts(bytes.fromhex(case.result))
      assert struct.unpack_from("<HH", got, 6) == (0x0008, 8)

  def test_local_headers_leave_crc_and_sizes_to_the_descriptor(self) -> None:
    got = streamed_xlsx(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS))
    assert struct.unpack_from("<IHHHHHIII", got, 0) == (0x04034B50, 20, 0x0008, 0, 0, 0, 0, 0, 0)

  def test_handelsbanken_rows_match_ts(self, parity_fixture) -> None:
    expected = parity_fixture("platform/handelsbanken_xlsx_rows.expected.json.gz").cases[0].result
    assert parity_diff(HANDELSBANKEN_XLSX_ROWS, expected) == []

  def test_shared_strings_are_deduplicated_and_escaped(self) -> None:
    parts = xlsx_parts(XlsxSheet(rows=[["a & b", "a & b", "<x>"]]))
    assert '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="2" uniqueCount="2">' in parts["xl/sharedStrings.xml"]
    assert "<si><t xml:space=\"preserve\">&lt;x&gt;</t></si>" in parts["xl/sharedStrings.xml"]

  @pytest.mark.parametrize(("index", "name"), [(0, "A"), (25, "Z"), (26, "AA"), (27, "AB"), (701, "ZZ"), (702, "AAA")])
  def test_column_names_are_excels(self, index: int, name: str) -> None:
    assert column_name(index) == name


class TestDamagedXlsx:
  def test_sheet1_data_starts_with_sixteen_fill_bytes(self) -> None:
    damaged = damaged_xlsx([["Namn", "Belopp"], ["Kund AB", "100"]], fill=0xFF)
    with zipfile.ZipFile(io.BytesIO(damaged)) as z:
      at = z.getinfo("xl/worksheets/sheet1.xml").header_offset
    assert struct.unpack_from("<H", damaged, at + 8)[0] == 8
    name_length, extra_length = struct.unpack_from("<HH", damaged, at + 26)
    start = at + 30 + name_length + extra_length
    assert damaged[start : start + 16] == b"\xff" * 16

  def test_the_damage_breaks_sheet1_only(self) -> None:
    damaged = damaged_xlsx([["Namn"], ["Kund AB"]])
    with zipfile.ZipFile(io.BytesIO(damaged)) as z:
      assert z.read("[Content_Types].xml")
      with pytest.raises(Exception):  # noqa: B017 (zlib.error or BadZipFile, whichever the damage gives)
        z.read("xl/worksheets/sheet1.xml")


class TestRepresentativeCompanies:
  @staticmethod
  def _as_ts(c: RepresentativeCompany) -> dict[str, Any]:
    return {
      "name": c.name,
      "id": c.id,
      "companies": c.companies,
      "company_settings": c.company_settings,
      "grants": c.grants,
      "disabledConfigKeys": c.disabled_config_keys,
      "subscription": c.subscription,
      "navFlags": c.nav_flags,
      "hasExpenseClaims": c.has_expense_claims,
      "hasPosConnection": c.has_pos_connection,
    }

  @ENTITLEMENT_KEYS_AT_PIN
  def test_companies_and_tables_match_ts(self, parity_fixture) -> None:
    expected = parity_fixture("platform/representative_companies.expected.json.gz").cases[0].result
    got = [{"company": self._as_ts(c), "tables": representative_company_tables(c)} for c in REPRESENTATIVE_COMPANIES]
    assert parity_diff(got, expected) == []

  def test_everything_but_the_paid_grants_matches_ts(self, parity_fixture) -> None:
    expected = parity_fixture("platform/representative_companies.expected.json.gz").cases[0].result
    got = [{"company": self._as_ts(c), "tables": representative_company_tables(c)} for c in REPRESENTATIVE_COMPANIES]
    for row in (*got, *expected):
      row["company"].pop("grants")
      row["tables"].pop("rpc:company_capability_grant_rows")
    assert parity_diff(got, expected) == []
    assert [g["capability_key"] for g in REPRESENTATIVE_COMPANIES[2].grants] == ["skatteverket", "email_send"]

  def test_ids_are_distinct(self) -> None:
    assert len({c.id for c in REPRESENTATIVE_COMPANIES}) == len(REPRESENTATIVE_COMPANIES) == 6


class TestFullRawTransaction:
  def test_sets_every_raw_transaction_field(self) -> None:
    # The TS typed the row Required<RawTransaction>: a field added to RawTransaction must be added to the row.
    assert set(full_raw_transaction()) == set(get_type_hints(RawTransaction))

  def test_row_matches_ts(self, parity_fixture) -> None:
    expected = parity_fixture("platform/full_raw_transaction.expected.json.gz").cases[0].result
    row = dict(full_raw_transaction())
    assert row["external_id"].startswith("full-raw-") and len(row["external_id"]) == len("full-raw-") + 8
    row["external_id"] = "full-raw-<random>"
    assert parity_diff(row, expected) == []

  def test_external_ids_differ_and_overrides_apply(self) -> None:
    assert full_raw_transaction()["external_id"] != full_raw_transaction()["external_id"]
    assert full_raw_transaction(external_id="x", amount=Decimal("1"))["external_id"] == "x"


def _from_recording(value: Any) -> Any:
  # The recording's undefined, by type: pytest loads this conftest under its own module name as well.
  if type(value).__name__ == type(UNDEFINED).__name__:
    return engine_input.UNDEFINED
  if isinstance(value, list):
    return [_from_recording(v) for v in value]
  return value


class TestEngineInput:
  def test_record_engine_call_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(engine_input.record_engine_call, parity_fixture("platform/engine_input_record.expected.json.gz"), args=_from_recording)

  def test_without_event_links_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(engine_input.without_event_links, parity_fixture("platform/engine_input_without_links.expected.json.gz"))

  def test_event_links_of_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(engine_input.event_links_of, parity_fixture("platform/engine_input_links_of.expected.json.gz"))

  def test_calls_without_event_links_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(engine_input.calls_without_event_links, parity_fixture("platform/engine_input_calls_without_links.expected.json.gz"))

  def test_role_for_kind_matches_ts(self, parity_fixture, assert_parity) -> None:
    assert_parity(engine_input.role_for_kind, parity_fixture("platform/engine_input_role_for_kind.expected.json.gz"))

  def test_none_is_recorded_as_null_not_as_absent(self) -> None:
    assert engine_input.record_engine_call([object(), None]) == [2, "<supabase>", None]
    assert engine_input.record_engine_call([object(), engine_input.UNDEFINED]) == [1, "<supabase>"]


def _ts_lines(lines: Any) -> list[dict[str, Any]]:
  return [{"accountNumber": line.account_number, "debitAmount": line.debit_amount, "creditAmount": line.credit_amount} for line in lines]


class TestPgFixtureConstants:
  """tests/pg/bank-row-shapes.ts and tests/pg/kontantmetod-carry-fixtures.ts: the shapes' answers and the lines."""

  def test_constants_match_ts(self, parity_fixture) -> None:
    expected = parity_fixture("platform/pg_fixture_constants.expected.json.gz").cases[0].result
    actual = {
      "shapes": {
        shape: {"booked": e.booked, "open": e.open, **({"gate": e.gate} if e.gate is not None else {})} for shape, e in bank_row_shapes.SHAPES.items()
      },
      "amount": bank_row_shapes.AMOUNT,
      "date": bank_row_shapes.DATE.isoformat(),
      "bankLines": [_ts_lines(bank_row_shapes.bank_lines(1250)), _ts_lines(bank_row_shapes.bank_lines(Decimal("-12.5"), "1931"))],
      "periodEnd": kontantmetod_carry.PERIOD_END.isoformat(),
      "customerCarryLines": _ts_lines(kontantmetod_carry.CUSTOMER_CARRY_LINES),
      "supplierCarryLines": _ts_lines(kontantmetod_carry.SUPPLIER_CARRY_LINES),
    }
    assert parity_diff(actual, expected) == []
