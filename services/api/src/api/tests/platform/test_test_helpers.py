"""The test helpers platform.knowledge.01 ports (tests/helpers.ts factories, tests/fixtures/receipt-images.ts,
tests/pg/sie-writer-fixture.ts) and platform.knowledge.10 ports (tests/sru-validators.ts). Accounted has no tests of
its own for them; these pin the contracts other modules' tests rely on.
"""

import hashlib
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from api.tests.fixtures.accounted_rows import make_categorization_template, make_journal_entry, make_receipt, make_sie_voucher, make_supplier, make_transaction
from api.tests.fixtures.pg import insert_company, insert_user, scalar
from api.tests.fixtures.receipt_images import RECEIPT_IMAGE_FORMATS, receipt_image
from api.tests.fixtures.sie_writer import sie_writer_entries
from api.tests.fixtures.sru_validators import validate_ink2_blanketter_sru, validate_ne_blanketter_sru
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# sha256 of Accounted's files, so a copy that a tool re-encodes or truncates is caught.
RECEIPT_IMAGE_SHA256 = {
  "jpeg": "b42e5a2b54d8a7706b15cda81921e43c4355630b51b9cec2d958f4dd77cabe90",
  "png": "bf70c48400b562a7441ee8d499bca7450c961fbedd017b3cc4059d1d0c87c832",
  "webp": "839d2fd2441cffd168151d24208b966b630087e39325e04ac0623a361625243f",
  "embedded-pdf": "2a45eb58ccc458c54bad9749dedf7c01789c203a380127d870efbfad4385569f",
  "heic": "ecc6518d45d8f174a809f6fb9e5f35ef2242b64ad67ba0d9883fcff49ab5be7b",
}

BATCH = text("SELECT company_id, user_id, filename, status, sie_type FROM sie_imports WHERE id = :id")


class TestReceiptImages:
  def test_formats_are_the_re_encoded_three(self) -> None:
    assert RECEIPT_IMAGE_FORMATS == ("jpeg", "png", "webp")

  @pytest.mark.parametrize(
    ("fmt", "magic"),
    [("jpeg", b"\xff\xd8\xff"), ("png", b"\x89PNG\r\n\x1a\n"), ("webp", b"RIFF"), ("embedded-pdf", b"\xff\xd8\xff")],
  )
  def test_files_carry_their_format_signature(self, fmt: str, magic: bytes) -> None:
    assert receipt_image(fmt).startswith(magic)  # type: ignore[arg-type]

  def test_webp_and_heic_containers(self) -> None:
    assert receipt_image("webp")[8:12] == b"WEBP"
    assert receipt_image("heic")[4:12] == b"ftypheic"

  def test_embedded_pdf_hides_the_pdf_marker_in_a_jpeg_comment(self) -> None:
    data = receipt_image("embedded-pdf")
    assert data[2:4] == b"\xff\xfe"
    assert b"%PDF-" in data
    assert b"%PDF-" not in receipt_image("jpeg")

  @pytest.mark.parametrize("fmt", list(RECEIPT_IMAGE_SHA256))
  def test_bytes_are_accounteds(self, fmt: str) -> None:
    assert hashlib.sha256(receipt_image(fmt)).hexdigest() == RECEIPT_IMAGE_SHA256[fmt]  # type: ignore[arg-type]


class TestRowFactories:
  def test_overrides_win_and_ids_are_fresh(self) -> None:
    a, b = make_transaction(), make_transaction(amount=-100, category="expense_other")
    assert a["id"] != b["id"] and a["id"].startswith("test-")
    assert (a["amount"], b["amount"], b["category"]) == (-299, -100, "expense_other")

  def test_fractional_defaults_are_decimals(self) -> None:
    receipt = make_receipt()
    assert receipt["vat_amount"] == Decimal("59.8") and receipt["extraction_confidence"] == Decimal("0.95")
    assert make_categorization_template()["confidence"] == Decimal("0.7")

  def test_account_numbers_are_strings(self) -> None:
    assert make_supplier()["default_expense_account"] == "6200"
    assert make_categorization_template()["vat_account"] == "2641"

  def test_journal_entry_defaults(self) -> None:
    entry = make_journal_entry()
    assert (entry["status"], entry["voucher_series"], entry["voucher_number"]) == ("posted", "A", 1)

  def test_sie_voucher_balances_and_takes_overrides(self) -> None:
    voucher = make_sie_voucher()
    assert voucher["date"] == date(2024, 6, 15)
    assert sum(line["amount"] for line in voucher["lines"]) == 0
    assert make_sie_voucher(number=7, lines=[])["lines"] == [] and make_sie_voucher(number=7)["number"] == 7


@pytest.mark.asyncio
class TestSieWriterEntries:
  async def test_without_a_batch_a_completed_one_is_made_and_ordinals_follow_the_order(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    prepared = await sie_writer_entries(session, company_id, user_id, [{"series": "A"}, {"series": "B"}])
    batch = prepared[0]["sieImportId"]
    assert [entry["sourceOrdinal"] for entry in prepared] == [0, 1]
    assert {entry["sieImportId"] for entry in prepared} == {batch}
    row = (await session.execute(BATCH, {"id": batch})).one()
    assert (row.company_id, row.user_id, row.filename, row.status, row.sie_type) == (company_id, user_id, "writer-regression.se", "completed", 4)

  async def test_an_entry_that_names_a_batch_gives_it_to_the_others(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    named, other = uuid4(), uuid4()
    before = await scalar(session, "SELECT count(*) FROM sie_imports WHERE company_id = :c", c=company_id)
    prepared = await sie_writer_entries(session, company_id, user_id, [{"sieImportId": None}, {"sieImportId": named}, {"sieImportId": other}])
    assert [entry["sieImportId"] for entry in prepared] == [named, named, other]
    assert [entry["sourceOrdinal"] for entry in prepared] == [0, 1, 2]
    assert await scalar(session, "SELECT count(*) FROM sie_imports WHERE company_id = :c", c=company_id) == before


def _ink2_block(form: str) -> str:
  return f"#BLANKETT {form}-2025P4\n#IDENTITET 5566778899 20260101 120000\n#NAMN Testbolaget AB\n#BLANKETTSLUT\n"


INK2_SRU = _ink2_block("INK2") + _ink2_block("INK2R") + _ink2_block("INK2S") + "#FIL_SLUT\n"
NE_SRU = (
  "#BLANKETT NE-2025P4\n#IDENTITET 198001011234 20260101 120000\n#NAMN Test Testsson\n"
  + "#UPPGIFT 7011 20250101\n#UPPGIFT 7012 20251231\n#BLANKETTSLUT\n#FIL_SLUT\n"
)


class TestSruValidators:
  def test_a_complete_ink2_file_is_valid(self):
    result = validate_ink2_blanketter_sru(INK2_SRU)
    assert result.errors == []
    assert result.is_valid

  def test_ink2_reports_every_missing_block_and_the_blankettslut_count(self):
    result = validate_ink2_blanketter_sru(_ink2_block("INK2"))
    assert not result.is_valid
    assert result.errors == [
      "Missing INK2R blankett block",
      "Missing INK2S blankett block",
      "Missing #FIL_SLUT terminator",
      "Expected 3 BLANKETTSLUT, found 1",
    ]

  def test_ink2_names_the_block_missing_identitet_or_namn(self):
    content = INK2_SRU.replace("#BLANKETT INK2R-2025P4\n#IDENTITET 5566778899 20260101 120000\n#NAMN Testbolaget AB\n", "#BLANKETT INK2R-2025P4\n")
    assert validate_ink2_blanketter_sru(content).errors == ["Blankett INK2R-2025P4 missing #IDENTITET", "Blankett INK2R-2025P4 missing #NAMN"]

  def test_ink2_takes_the_type_up_to_a_carriage_return_and_calls_an_empty_one_unknown(self):
    content = INK2_SRU.replace("#IDENTITET 5566778899 20260101 120000\n#NAMN Testbolaget AB\n", "", 1)
    assert validate_ink2_blanketter_sru(content.replace("\n", "\r\n")).errors == [
      "Blankett INK2-2025P4 missing #IDENTITET",
      "Blankett INK2-2025P4 missing #NAMN",
    ]
    empty_type = "#BLANKETT \n#BLANKETTSLUT\n"
    assert validate_ink2_blanketter_sru(empty_type).errors[-2:] == ["Blankett unknown missing #IDENTITET", "Blankett unknown missing #NAMN"]

  def test_a_bare_carriage_return_starts_a_line_as_in_the_js_m_flag(self):
    assert validate_ink2_blanketter_sru(INK2_SRU.replace("\n", "\r")).is_valid
    assert validate_ne_blanketter_sru(NE_SRU.replace("\n", "\r")).is_valid
    assert validate_ne_blanketter_sru(NE_SRU.replace("\n", "\u2028")).is_valid

  def test_a_tag_inside_a_line_does_not_count(self):
    assert validate_ne_blanketter_sru(NE_SRU.replace("\n#FIL_SLUT", " #FIL_SLUT")).errors == ["Missing #FIL_SLUT terminator"]

  def test_a_complete_ne_file_is_valid(self):
    result = validate_ne_blanketter_sru(NE_SRU)
    assert result.errors == []
    assert result.is_valid

  def test_ne_reports_every_missing_field(self):
    assert validate_ne_blanketter_sru("#BLANKETTSLUT\n#BLANKETTSLUT\n").errors == [
      "Missing #BLANKETT NE- block",
      "Missing #IDENTITET",
      "Missing #NAMN",
      "Missing #UPPGIFT 7011 (räkenskapsårets början)",
      "Missing #UPPGIFT 7012 (räkenskapsårets slut)",
      "Missing #FIL_SLUT terminator",
      "Expected 1 #BLANKETTSLUT, found 2",
    ]
