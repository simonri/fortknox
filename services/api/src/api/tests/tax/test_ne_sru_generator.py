"""Port of src/lib/reports/ne-bilaga/__tests__/sru-generator.test.ts (27 cases): INFO.SRU and BLANKETTER.SRU of an NE-bilaga."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.common.invariants.org_number import FilingIdentityError
from api.tax.ne_bilaga.sru_generator import NESruBlockedError, generate_ne_sru_submission, get_zip_filename
from api.tax.sru.encoding import encode_iso_8859_1
from api.tests.fixtures.sru_validators import validate_ne_blanketter_sru

BALANS_RUTOR = [f"B{n}" for n in range(1, 17)]


def make_declaration(
  *,
  rutor: dict[str, int] | None = None,
  company: dict[str, Any] | None = None,
  year: dict[str, Any] | None = None,
  sida2: dict[str, int] | None = None,
  balans: dict[str, int] | None = None,
  blockers: list[str] | None = None,
) -> dict[str, Any]:
  """A year with 198 200 kr in result; every argument overrides the named fields only."""
  all_rutor = {"R1": 500_000, "R2": 0, "R3": 0, "R4": 1_200, "R5": 120_000, "R6": 80_000, "R7": 0, "R8": 3_000, "R9": 0, "R10": 20_000, "R11": 198_200}
  all_rutor |= rutor or {}
  adjusted = {"R13": 0, "R14": 0, **(sida2 or {})}
  return {
    "fiscalYear": {"id": "fp-1", "name": "Räkenskapsår 2024", "start": "2024-01-01", "end": "2024-12-31", "isClosed": True, **(year or {})},
    "rutor": all_rutor,
    "breakdown": {ruta: {"accounts": [], "total": total} for ruta, total in all_rutor.items()},
    "companyInfo": {
      "companyName": "Östgöta Träförädling",
      "orgNumber": "199001019802",
      "entityType": "enskild_firma",
      "addressLine1": "Storgatan 1",
      "postalCode": "111 22",
      "city": "Stockholm",
      "email": "agare@example.se",
      **(company or {}),
    },
    "warnings": [],
    "bookedResult": Decimal(all_rutor["R11"]),
    "sruBlockers": blockers or [],
    "balans": {**dict.fromkeys(BALANS_RUTOR, 0), **(balans or {})},
    "balansBreakdown": {ruta: {"accounts": [], "total": 0} for ruta in BALANS_RUTOR},
    "sida2": {"R12": all_rutor["R11"], **adjusted},
    "sida2Breakdown": {ruta: {"items": [], "total": total} for ruta, total in adjusted.items()},
  }


def info(**overrides: Any) -> str:
  return generate_ne_sru_submission(make_declaration(**overrides))["infoSru"]


def blanketter(**overrides: Any) -> str:
  return generate_ne_sru_submission(make_declaration(**overrides))["blanketterSru"]


class TestInfoSru:
  def test_declares_produkt_sru_never_the_ku_code_kontrolluppgifter(self) -> None:
    assert "#PRODUKT SRU" in info()
    assert "KONTROLLUPPGIFTER" not in info()

  def test_uses_the_valid_skapad_post_not_the_legacy_skapat_typo(self) -> None:
    assert re.search(r"#SKAPAD \d{8} \d{6}", info())
    assert "#SKAPAT" not in info()

  def test_has_the_databeskrivning_and_medielev_blocks_with_mandatory_posts(self) -> None:
    sru = info()
    for post in (
      "#DATABESKRIVNING_START",
      "#FILNAMN BLANKETTER.SRU",
      "#DATABESKRIVNING_SLUT",
      "#MEDIELEV_START",
      "#ORGNR 199001019802",
      "#NAMN Östgöta Träförädling",
      "#POSTNR 11122",
      "#POSTORT Stockholm",
      "#MEDIELEV_SLUT",
    ):
      assert post in sru


class TestBlanketterSru:
  def test_emits_a_single_ne_blankett_block_terminated_by_fil_slut(self) -> None:
    sru = blanketter()
    assert "#BLANKETT NE-2024P4" in sru
    assert re.search(r"#IDENTITET 199001019802 \d{8} \d{6}", sru)
    assert "#NAMN Östgöta Träförädling" in sru
    assert "#BLANKETTSLUT" in sru
    assert "#FIL_SLUT" in sru

  def test_emits_the_fiscal_year_date_fields_7011_and_7012(self) -> None:
    assert "#UPPGIFT 7011 20240101" in blanketter()
    assert "#UPPGIFT 7012 20241231" in blanketter()

  def test_maps_each_ruta_to_the_authoritative_bas_field_code(self) -> None:
    sru = blanketter()
    # R1, R4, R5, R6, R8, R10 and R11.
    for post in ("7400 500000", "7403 1200", "7500 120000", "7501 80000", "7503 3000", "7505 20000", "7440 198200"):
      assert f"#UPPGIFT {post}\r\n" in sru

  def test_does_not_use_the_old_wrong_73xx_field_codes(self) -> None:
    # The full #UPPGIFT prefix, not a bare substring: the stamps can hold the digits.
    for code in ("7310", "7350", "7000"):
      assert f"#UPPGIFT {code}" not in blanketter()

  def test_omits_uppgift_lines_for_zero_value_rutor(self) -> None:
    # R2, R3, R7 and R9.
    for code in ("7401", "7402", "7502", "7504"):
      assert f"#UPPGIFT {code}" not in blanketter()

  def test_renders_a_negative_result_with_a_minus_sign(self) -> None:
    assert "#UPPGIFT 7440 -5000" in blanketter(rutor={"R11": -5_000})


class TestIdentityNormalization:
  def test_passes_a_12_digit_personnummer_through_unchanged_no_16_prefix(self) -> None:
    sru = info(company={"orgNumber": "19900101-9802"})
    assert "#ORGNR 199001019802" in sru
    assert "#ORGNR 16" not in sru

  def test_expands_a_10_digit_personnummer_to_12_digits_with_a_birth_century(self) -> None:
    assert "#ORGNR 199001019802" in info(company={"orgNumber": "900101-9802"})

  def test_takes_the_most_recent_birth_date_not_after_today_the_century_moms_and_agi_file_under(self) -> None:
    # Born 2008-12-15 (fabricated samordningsnummer): under 18 in the income year, and a century back would make the owner 117.
    assert "#ORGNR 200812759808" in info(company={"orgNumber": "0812759808"})

  def test_reads_a_plus_as_one_century_further_back(self) -> None:
    assert "#ORGNR 192401619808" in info(company={"orgNumber": "240161+9808"})

  def test_refuses_a_number_that_is_no_person_in_place_of_a_birth_century_on_it(self) -> None:
    with pytest.raises(FilingIdentityError, match="(?i)personnummer"):
      info(company={"orgNumber": "5566778899"})


class TestIdentityValidation:
  def test_refuses_when_the_personnummer_is_missing(self) -> None:
    with pytest.raises(FilingIdentityError, match="(?i)personnummer"):
      info(company={"orgNumber": None})

  def test_refuses_when_the_identity_has_an_unexpected_length(self) -> None:
    with pytest.raises(FilingIdentityError, match="(?i)personnummer"):
      info(company={"orgNumber": "12345"})


class TestR11Check:
  def test_refuses_the_file_when_the_declaration_has_a_blocker_naming_it(self) -> None:
    blocker = "Konto 8470 Egen post (100,00 kr debet) hör inte till någon ruta i NE-bilagan."
    with pytest.raises(NESruBlockedError, match=re.escape(blocker)) as refused:
      info(blockers=[blocker])
    assert refused.value.blockers == [blocker]


class TestValidateNeBlanketterSru:
  def test_passes_on_generated_output(self) -> None:
    result = validate_ne_blanketter_sru(blanketter())
    assert result.is_valid
    assert result.errors == []

  def test_fails_when_fil_slut_is_missing(self) -> None:
    result = validate_ne_blanketter_sru(blanketter().replace("#FIL_SLUT", ""))
    assert not result.is_valid
    assert "Missing #FIL_SLUT terminator" in result.errors

  def test_fails_when_the_mandatory_fiscal_year_date_field_7011_is_missing(self) -> None:
    result = validate_ne_blanketter_sru(re.sub(r"#UPPGIFT 7011 \d+\r?\n", "", blanketter()))
    assert not result.is_valid
    assert any("7011" in error for error in result.errors)


class TestIso88591Encoding:
  def test_encodes_swedish_letters_as_latin_1_bytes_not_utf_8_and_not_a_question_mark(self) -> None:
    encoded = encode_iso_8859_1(info())
    assert 0xD6 in encoded  # Ö
    assert 0xF6 in encoded  # ö
    assert 0x3F not in encoded  # "?"
    assert 0xC3 not in encoded  # a UTF-8 lead byte

  def test_replaces_a_character_outside_latin_1_per_utf_16_unit(self) -> None:
    assert encode_iso_8859_1("a€\N{GRINNING FACE}ÿ") == b"a???\xff"


class TestGetZipFilename:
  def test_produces_ne_sru_id_year_zip(self) -> None:
    assert get_zip_filename(make_declaration()) == "NE_SRU_199001019802_2024.zip"

  def test_uses_the_income_year_for_a_broken_fiscal_year(self) -> None:
    assert get_zip_filename(make_declaration(year={"start": "2024-05-01", "end": "2025-04-30"})) == "NE_SRU_199001019802_2025.zip"


class TestBalansrakningAndSida2:
  BALANS = {"B4": 48_000, "B7": 25_000, "B8": 3_000, "B9": 81_500, "B10": -16_500, "B13": 150_000, "B15": 9_000, "B16": 15_000}

  def test_files_b1_b16_before_the_rakenskapsschema_zero_rows_left_out_a_negative_b10_with_its_sign(self) -> None:
    sru = blanketter(balans=self.BALANS)
    codes = [line.split()[1] for line in sru.split("\r\n") if line.startswith("#UPPGIFT ")]
    for post in ("7212 48000", "7250 25000", "7280 81500", "7300 -16500", "7380 150000"):
      assert f"#UPPGIFT {post}\r\n" in sru
    assert "7381" not in codes
    assert "7200" not in codes
    assert codes.index("7383") < codes.index("7400")
    assert validate_ne_blanketter_sru(sru).errors == []

  def test_carries_the_booked_result_to_sida_2_as_r12_after_r11(self) -> None:
    sru = blanketter()
    assert "#UPPGIFT 7440 198200" in sru
    assert "#UPPGIFT 7600 198200" in sru
    assert sru.index("#UPPGIFT 7600") > sru.index("#UPPGIFT 7440")

  def test_files_r13_and_r14_after_r12_as_positive_amounts_and_leaves_each_out_at_zero(self) -> None:
    sru = blanketter(sida2={"R13": 4_120, "R14": 49})
    assert "#UPPGIFT 7601 4120" in sru
    assert "#UPPGIFT 7700 49" in sru
    assert sru.index("#UPPGIFT 7600") < sru.index("#UPPGIFT 7601") < sru.index("#UPPGIFT 7700")
    assert "#UPPGIFT 7601" not in blanketter()
    assert "#UPPGIFT 7700" not in blanketter()

  def test_files_a_loss_on_r12_with_its_sign_and_leaves_r12_out_at_zero(self) -> None:
    assert "#UPPGIFT 7600 -5000" in blanketter(rutor={"R1": 0, "R4": 0, "R11": -5_000})
    assert "#UPPGIFT 7600" not in blanketter(rutor=dict.fromkeys(("R1", "R4", "R5", "R6", "R8", "R10", "R11"), 0))


def test_the_submission_is_stamped_with_the_instant_it_was_made() -> None:
  submission = generate_ne_sru_submission(make_declaration(), now=datetime(2026, 1, 5, 23, 30, tzinfo=UTC))
  assert submission["generatedAt"] == "2026-01-05T23:30:00.000Z"
  assert "#IDENTITET 199001019802 20260106 003000\r\n" in submission["blanketterSru"]
