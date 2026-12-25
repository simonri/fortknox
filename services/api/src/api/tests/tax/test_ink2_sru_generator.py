"""Port of src/lib/reports/ink2/__tests__/sru-generator.test.ts (26 cases), plus the refusal and the positive-only rule of
the huvudblankett, which Accounted has no case for."""

import pytest
from api.tax.ink2.sru_generator import Ink2SruBlockedError, generate_sru_submission, get_zip_filename
from api.tests.fixtures.sru_validators import validate_ink2_blanketter_sru
from api.tests.tax.ink2_sru_helpers import extract_block, make_declaration


def info(**overrides: object) -> str:
  return generate_sru_submission(make_declaration(**overrides))["infoSru"]  # type: ignore[arg-type]


def blanketter(**overrides: object) -> str:
  return generate_sru_submission(make_declaration(**overrides))["blanketterSru"]  # type: ignore[arg-type]


class TestGenerateSruSubmission:
  def test_produces_valid_info_sru(self) -> None:
    sru = info()
    for line in (
      "#DATABESKRIVNING_START",
      "#PRODUKT SRU",
      "#FILNAMN BLANKETTER.SRU",
      "#DATABESKRIVNING_SLUT",
      "#MEDIELEV_START",
      "#ORGNR 165566778899",
      "#NAMN Test AB",
      "#POSTNR 11122",
      "#POSTORT Stockholm",
      "#MEDIELEV_SLUT",
    ):
      assert line in sru

  def test_formats_org_number_as_12_digit_with_century_prefix_16(self) -> None:
    assert "#ORGNR 165566778899" in info()
    assert "#IDENTITET 165566778899" in blanketter()

  def test_handles_org_number_already_in_12_digit_format(self) -> None:
    assert "#ORGNR 165566778899" in info(company={"orgNumber": "165566778899", "addressLine1": None, "email": None})

  def test_produces_three_blankett_blocks_in_blanketter_sru(self) -> None:
    sru = blanketter()
    for line in ("#BLANKETT INK2-2025P4", "#BLANKETT INK2R-2025P4", "#BLANKETT INK2S-2025P4", "#FIL_SLUT"):
      assert line in sru

  def test_validates_the_generated_blanketter_sru(self) -> None:
    validation = validate_ink2_blanketter_sru(blanketter())
    assert validation.is_valid
    assert validation.errors == []

  def test_uses_correct_period_suffix_for_calendar_year(self) -> None:
    assert "INK2-2025P4" in blanketter()

  def test_uses_p1_suffix_for_fiscal_year_ending_in_jan_apr(self) -> None:
    assert "INK2-2025P1" in blanketter(start="2024-05-01", end="2025-04-30")

  def test_uses_p3_suffix_for_a_fiscal_year_ending_in_july_or_august(self) -> None:
    sru = blanketter(start="2024-09-01", end="2025-08-31")
    assert "#BLANKETT INK2-2025P3" in sru
    assert "#BLANKETT INK2R-2025P3" in sru
    assert "#BLANKETT INK2S-2025P3" in sru

  def test_uses_p2_suffix_for_fiscal_year_ending_in_may_june(self) -> None:
    assert "INK2-2025P2" in blanketter(start="2024-09-01", end="2025-06-30")

  def test_excludes_zero_value_uppgift_lines(self) -> None:
    block = extract_block(blanketter(), "INK2R")
    assert "#UPPGIFT 7201" not in block
    assert "#UPPGIFT 7215 50000" in block

  def test_includes_fiscal_year_fields_7011_and_7012_in_each_block(self) -> None:
    sru = blanketter()
    for prefix in ("INK2-", "INK2R", "INK2S"):
      block = extract_block(sru, prefix)
      assert "#UPPGIFT 7011 20250101" in block
      assert "#UPPGIFT 7012 20251231" in block

  def test_each_blankett_block_has_identitet_and_namn(self) -> None:
    blocks = blanketter().split("#BLANKETT ")[1:]
    assert len(blocks) == 3
    for block in blocks:
      assert "#IDENTITET 165566778899" in block
      assert "#NAMN Test AB" in block
      assert "#BLANKETTSLUT" in block

  def test_reports_cost_fields_as_positive_values_per_skatteverket_convention(self) -> None:
    block = extract_block(blanketter(), "INK2R")
    assert "#UPPGIFT 7513 100000" in block
    assert "#UPPGIFT 7522 3000" in block

  def test_handles_bokslutsdispositioner_fields_with_correct_sign(self) -> None:
    # 7524 lämnade koncernbidrag and 7525 avsättning periodiseringsfond (costs), 7419 mottagna koncernbidrag (income).
    block = extract_block(blanketter(ink2r={"7524": 50_000, "7525": 30_000, "7419": 20_000}), "INK2R")
    assert "#UPPGIFT 7524 50000" in block
    assert "#UPPGIFT 7525 30000" in block
    assert "#UPPGIFT 7419 20000" in block

  def test_includes_ink2s_with_overskott_underskott(self) -> None:
    block = extract_block(blanketter(), "INK2S")
    assert "#UPPGIFT 7650 302000" in block
    assert "#UPPGIFT 7670 302000" in block
    assert "#UPPGIFT 7750" not in block
    assert "#UPPGIFT 7770" not in block

  def test_includes_saved_non_deductible_and_non_taxable_adjustments_in_ink2s(self) -> None:
    block = extract_block(blanketter(ink2s={"7653": 5_244, "7753": 0, "7754": 1_000}), "INK2S")
    assert "#UPPGIFT 7653 5244" in block
    assert "#UPPGIFT 7754 1000" in block

  def test_files_the_schablonintakt_on_7654_in_form_order_and_omits_it_at_zero(self) -> None:
    assert "#UPPGIFT 7654" not in extract_block(blanketter(), "INK2S")
    block = extract_block(blanketter(ink2s={"7754": 1_000, "7654": 3_920, "7763": 100_000}), "INK2S")
    assert "#UPPGIFT 7654 3920" in block
    # 4.5c before 4.6a before 4.14 a.
    assert block.index("#UPPGIFT 7754") < block.index("#UPPGIFT 7654") < block.index("#UPPGIFT 7763")

  def test_files_the_prior_year_deficit_on_7763_and_omits_it_at_zero(self) -> None:
    assert "#UPPGIFT 7763" not in extract_block(blanketter(), "INK2S")
    block = extract_block(blanketter(ink2={"7104": 202_000}, ink2s={"7763": 100_000, "7670": 202_000}), "INK2S")
    assert "#UPPGIFT 7763 100000" in block
    assert "#UPPGIFT 7670 202000" in block
    # Field order follows the form: 4.14 a before 4.15.
    assert block.index("#UPPGIFT 7763") < block.index("#UPPGIFT 7670")

  def test_ink2_block_includes_overskott(self) -> None:
    block = extract_block(blanketter(), "INK2-")
    assert "#UPPGIFT 7104 302000" in block
    assert "#UPPGIFT 7114" not in block

  def test_uses_crlf_line_endings(self) -> None:
    assert "\r\n" in info()
    assert "\r\n" in blanketter()

  def test_sanitizes_hash_from_company_name(self) -> None:
    assert "#NAMN Test 1 AB" in info(company={"companyName": "Test #1 AB"})

  def test_the_huvudblankett_files_positive_amounts_only(self) -> None:
    block = extract_block(blanketter(ink2={"7104": -1, "7114": 5, "7132": 7, "7133": -2}), "INK2-")
    assert "#UPPGIFT 7104" not in block
    assert "#UPPGIFT 7114 5" in block
    assert "#UPPGIFT 7132 7" in block
    assert "#UPPGIFT 7133" not in block

  def test_refuses_a_declaration_with_sru_blockers(self) -> None:
    declaration = make_declaration()
    declaration["sruBlockers"] = ["Ett.", "Två."]
    with pytest.raises(Ink2SruBlockedError, match=r"^Ett\. Två\.$") as refused:
      generate_sru_submission(declaration)
    assert refused.value.blockers == ["Ett.", "Två."]


class TestValidateInk2BlanketterSru:
  def test_validates_a_correct_blanketter_sru(self) -> None:
    assert validate_ink2_blanketter_sru(blanketter()).is_valid

  def test_detects_missing_ink2r_block(self) -> None:
    result = validate_ink2_blanketter_sru(
      "".join(
        [
          "#BLANKETT INK2-2025P4\r\n#IDENTITET 165566778899 20250101 100000\r\n#NAMN Test\r\n#BLANKETTSLUT\r\n",
          "#BLANKETT INK2S-2025P4\r\n#IDENTITET 165566778899 20250101 100002\r\n#NAMN Test\r\n#BLANKETTSLUT\r\n",
          "#FIL_SLUT\r\n",
        ]
      )
    )
    assert not result.is_valid
    assert "Missing INK2R blankett block" in result.errors

  def test_detects_missing_fil_slut(self) -> None:
    result = validate_ink2_blanketter_sru(
      "".join(
        [
          "#BLANKETT INK2-2025P4\r\n#IDENTITET x\r\n#NAMN T\r\n#BLANKETTSLUT\r\n",
          "#BLANKETT INK2R-2025P4\r\n#IDENTITET x\r\n#NAMN T\r\n#BLANKETTSLUT\r\n",
          "#BLANKETT INK2S-2025P4\r\n#IDENTITET x\r\n#NAMN T\r\n#BLANKETTSLUT\r\n",
        ]
      )
    )
    assert not result.is_valid
    assert "Missing #FIL_SLUT terminator" in result.errors


class TestGetZipFilename:
  def test_returns_correct_filename_format(self) -> None:
    assert get_zip_filename(make_declaration()) == "INK2_SRU_5566778899_2025.zip"

  def test_handles_missing_org_number(self) -> None:
    assert get_zip_filename(make_declaration(company={"orgNumber": None})) == "INK2_SRU_unknown_2025.zip"
