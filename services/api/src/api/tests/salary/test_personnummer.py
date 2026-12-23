"""Port of src/lib/salary/__tests__/personnummer.test.ts (56 cases) at f55bc8614: validation (samordningsnummer included), the
agreement with the AGI generator's IDENTITET pattern, birth date and age, masking and formatting, AES-GCM encryption
with its key guard, and the 10-to-12 digit expansion.

The TS lifted IDENTITET_PATTERN out of the generator's source text because the const was module-private; the port
exports it, so the sweep imports the generator's own compiled pattern (the drift the test exists to catch is still
caught: there is no copy here). JS RegExp.test is `search`, as the generator calls it.

Accounted's dev-key rule asked for a local NEXT_PUBLIC_SUPABASE_URL; here the shared store is the database, so it asks
for a local FORTKNOX_POSTGRES_HOST. The expansion's clock is an instant, read on the Swedish calendar.
"""

from datetime import datetime

import pytest
from api.salary.agi.xml_generator import IDENTITET_PATTERN
from api.salary.personnummer import (
  PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED,
  PersonnummerEncryptionNotConfiguredError,
  calculate_age,
  calculate_age_at_year_start,
  decrypt_personnummer,
  encrypt_personnummer,
  expand_personnummer_to_12,
  extract_birth_date,
  extract_last4,
  format_personnummer,
  mask_personnummer,
  validate_personnummer,
)
from api.settings import Environment, settings


def _pattern_accepts(value: str) -> bool:
  return IDENTITET_PATTERN.search(value) is not None


class TestValidatePersonnummer:
  def test_accepts_valid_12_digit_personnummer(self) -> None:
    assert validate_personnummer("199001019802")["valid"] is True

  def test_rejects_non_12_digit_input(self) -> None:
    result = validate_personnummer("9001019802")
    assert result["valid"] is False
    assert "12 siffror" in result["error"]

  def test_rejects_invalid_month(self) -> None:
    result = validate_personnummer("199013019802")
    assert result["valid"] is False
    assert "månad" in result["error"]

  def test_rejects_invalid_day(self) -> None:
    # Luhn-valid on purpose, so this proves the day check is what rejects it rather than the checksum failing first.
    result = validate_personnummer("199001329805")
    assert result["valid"] is False
    assert "dag" in result["error"]

  def test_strips_non_digits_before_validation(self) -> None:
    assert validate_personnummer("19900101-9802")["valid"] is True


class TestSamordningsnummer:
  """A samordningsnummer is a personnummer whose day field carries an added 60 (printed day 61-91). Skatteverket files
  these under FK215 exactly like a personnummer, so the employee validator accepts them too. All values are synthetic
  and check-digit valid."""

  def test_accepts_day_61_the_1st_offset_by_60(self) -> None:
    assert validate_personnummer("199001619809")["valid"] is True

  def test_accepts_day_91_the_31st_offset_by_60(self) -> None:
    assert validate_personnummer("199001919803")["valid"] is True

  def test_still_enforces_the_luhn_checksum_on_the_offset_form(self) -> None:
    result = validate_personnummer("199001619808")
    assert result["valid"] is False
    assert result["error"] == "Personnumrets kontrollsiffra stämmer inte. Kontrollera alla 12 siffror."

  def test_rejects_days_32_60_which_are_neither_a_day_nor_an_offset_day(self) -> None:
    assert validate_personnummer("199001329805")["valid"] is False
    assert validate_personnummer("199001609800")["valid"] is False

  def test_rejects_days_92_99_which_offset_back_to_day_32_39(self) -> None:
    assert validate_personnummer("199001929802")["valid"] is False
    assert validate_personnummer("199001999805")["valid"] is False


def with_check_digit(prefix11: str) -> str:
  """Append the Luhn check digit to an 11-digit YYYYMMDDNNN prefix, so in the sweep the day rule is the only thing
  that can decide a case."""
  for c in range(10):
    candidate = f"{prefix11}{c}"
    total = 0
    for i, ch in enumerate(candidate[2:]):
      d = int(ch)
      if i % 2 == 0:
        d *= 2
        if d > 9:
          d -= 9
      total += d
    if total % 10 == 0:
      return candidate
  raise AssertionError(f"No Luhn check digit exists for {prefix11}")


class TestAgreementWithTheAgiGeneratorIdentitetPattern:
  """The employee validator and the AGI generator must agree about who counts as a person: stricter refuses an
  employee we would file for, looser accepts one whose AGI Skatteverket rejects later."""

  # Skatteverket's pattern also allows day 60 (an unknown day of month, offset by 60); registering such a person has
  # never been supported, so the divergence is asserted rather than hidden.
  KNOWN_PATTERN_ONLY_DAYS = [60]

  def test_reads_a_working_pattern_out_of_the_generator(self) -> None:
    assert _pattern_accepts("199001019802") is True
    assert _pattern_accepts("199001329805") is False

  def test_builds_sweep_fixtures_with_a_genuinely_valid_check_digit(self) -> None:
    assert with_check_digit("19900101980") == "199001019802"
    assert with_check_digit("19900161980") == "199001619809"

  def test_accepts_exactly_the_days_the_generator_accepts_for_a_31_day_month(self) -> None:
    pattern_only: list[int] = []
    validator_only: list[int] = []
    for day in range(100):
      pnr = with_check_digit(f"199001{day:02d}980")
      pattern = _pattern_accepts(pnr)
      validator = validate_personnummer(pnr)["valid"]
      if pattern and not validator:
        pattern_only.append(day)
      if validator and not pattern:
        validator_only.append(day)
    assert pattern_only == self.KNOWN_PATTERN_ONLY_DAYS
    assert validator_only == []

  def test_does_not_accept_the_unknown_birth_date_forms_the_generator_allows(self) -> None:
    unknown_day = with_check_digit("19900160980")
    unknown_date = with_check_digit("19900065980")
    assert _pattern_accepts(unknown_day) is True
    assert _pattern_accepts(unknown_date) is True
    assert validate_personnummer(unknown_day)["valid"] is False
    assert validate_personnummer(unknown_date)["valid"] is False

  def test_is_looser_than_the_generator_for_short_months_both_offset_and_not(self) -> None:
    # The day check is a plain 1-31 range; the generator applies real calendar lengths.
    april31 = with_check_digit("19900431980")
    april91 = with_check_digit("19900491980")
    assert validate_personnummer(april31)["valid"] is True
    assert validate_personnummer(april91)["valid"] is True
    assert _pattern_accepts(april31) is False
    assert _pattern_accepts(april91) is False


class TestExtractLast4:
  def test_extracts_last_4_digits(self) -> None:
    assert extract_last4("199001019802") == "9802"

  def test_handles_dash_formatted_input(self) -> None:
    assert extract_last4("19900101-9802") == "9802"


class TestExtractBirthDate:
  def test_extracts_birth_date_from_12_digit_personnummer(self) -> None:
    result = extract_birth_date("199001019802")
    assert result["year"] == 1990
    assert result["month"] == 1
    assert result["day"] == 1

  def test_normalizes_the_samordningsnummer_day_offset_to_the_real_calendar_day(self) -> None:
    assert extract_birth_date("199001619809") == {"year": 1990, "month": 1, "day": 1}
    assert extract_birth_date("199001919803") == {"year": 1990, "month": 1, "day": 31}

  def test_leaves_ordinary_days_1_31_untouched(self) -> None:
    assert extract_birth_date("199006159802")["day"] == 15


class TestCalculateAge:
  def test_calculates_age_at_a_given_date(self) -> None:
    assert calculate_age("199001019802", "2026-04-14") == 36

  def test_returns_age_minus_one_before_birthday(self) -> None:
    assert calculate_age("199006159802", "2026-06-14") == 35
    assert calculate_age("199006159802", "2026-06-15") == 36

  def test_computes_samordningsnummer_age_from_the_real_calendar_day(self) -> None:
    assert calculate_age("199001619809", "2026-01-01") == 36
    assert calculate_age("199001619809", "2025-12-31") == 35
    assert calculate_age("199001919803", "2026-01-30") == 35
    assert calculate_age("199001919803", "2026-01-31") == 36


class TestCalculateAgeAtYearStart:
  # "vid årets ingång fyllt X" is applied as birth-year ranges: the age attained by December 31 of the prior year.
  def test_is_birth_year_based_same_birth_year_means_same_year_start_age(self) -> None:
    assert calculate_age_at_year_start("199006159802", 2026) == 35
    assert calculate_age_at_year_start("199012319802", 2026) == 35

  def test_does_not_count_a_january_1_birthday_as_attained_at_arets_ingang(self) -> None:
    assert calculate_age_at_year_start("199001019802", 2026) == 35
    assert calculate_age_at_year_start("200301011234", 2026) == 22
    assert calculate_age_at_year_start("200801011234", 2026) == 17


class TestMaskPersonnummer:
  def test_shows_birthdate_and_masks_the_4_digit_suffix(self) -> None:
    assert mask_personnummer("199001019802") == "19900101-XXXX"

  def test_strips_non_digits_before_masking(self) -> None:
    assert mask_personnummer("19900101-9802") == "19900101-XXXX"

  def test_masks_the_10_digit_form_without_showing_any_serial_digit(self) -> None:
    # An enskild firma's org number. The 8-digit slice used to show '90010198-XXXX': two serial digits.
    assert mask_personnummer("9001019802") == "900101-XXXX"
    assert mask_personnummer("900101-9802") == "900101-XXXX"

  def test_redacts_a_value_of_any_other_length_whole(self) -> None:
    assert mask_personnummer("199001019") == "XXXXXXXX-XXXX"
    assert mask_personnummer("") == "XXXXXXXX-XXXX"
    assert mask_personnummer(None) == "XXXXXXXX-XXXX"


class TestFormatPersonnummer:
  def test_formats_with_dash(self) -> None:
    assert format_personnummer("199001019802") == "19900101-9802"


class TestEncryptionRoundtrip:
  def test_encrypts_and_decrypts_correctly(self) -> None:
    pnr = "199001019802"
    encrypted = encrypt_personnummer(pnr)
    assert encrypted != pnr
    assert len(encrypted) > len(pnr)
    assert decrypt_personnummer(encrypted) == pnr

  def test_produces_different_ciphertexts_for_same_input_random_iv(self) -> None:
    pnr = "199001019802"
    assert encrypt_personnummer(pnr) != encrypt_personnummer(pnr)


def _no_key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "")
  monkeypatch.delenv("FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY", raising=False)
  extra = settings.model_extra
  if extra is not None:
    for name in ("personnummer_encryption_key", "fortknox_personnummer_encryption_key"):
      if name in extra:
        monkeypatch.delitem(extra, name)


class TestEncryptionKeyConfigurationGuard:
  """#1996."""

  def test_throws_a_coded_error_in_production_when_the_key_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    _no_key(monkeypatch)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError) as caught:
      encrypt_personnummer("199001019802")
    # The code is what the route wrapper dispatches on: a 503 with the registry message, not a generic 500.
    assert caught.value.code == PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED
    assert PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED == "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"

  def test_decrypt_is_guarded_the_same_way_genuine_ciphertext_no_key_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
    ciphertext = encrypt_personnummer("199001019802")
    monkeypatch.setattr(settings, "ENV", Environment.production)
    _no_key(monkeypatch)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError) as caught:
      decrypt_personnummer(ciphertext)
    assert caught.value.code == PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED

  def test_falls_back_to_the_deterministic_dev_key_under_the_test_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.testing)
    _no_key(monkeypatch)
    encrypted = encrypt_personnummer("199001019802")
    assert decrypt_personnummer(encrypted) == "199001019802"


def _outside_test_runner(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
  """A dev server or a script: ENV development, no key, the database on `host`."""
  _no_key(monkeypatch)
  monkeypatch.setattr(settings, "ENV", Environment.development)
  monkeypatch.setattr(settings, "POSTGRES_HOST", host)


HOSTED = "fortknox.cluster-abcdefg.eu-north-1.rds.amazonaws.com"


class TestDevKeyOnlyWhereItCannotReachASharedDatabase:
  """accounted#5: the dev key is public, so a value sealed with it in a shared database can never be opened by the real
  key. Outside the test runner it is allowed only against a local database."""

  @pytest.mark.parametrize("host", [HOSTED, "not a host", ""])
  def test_refuses_to_seal_against_a_database_that_is_not_local(self, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _outside_test_runner(monkeypatch, host)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError) as caught:
      encrypt_personnummer("199001019802")
    assert caught.value.code == PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED

  def test_refuses_to_open_with_the_dev_key_against_a_hosted_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
    ciphertext = encrypt_personnummer("199001019802")
    _outside_test_runner(monkeypatch, HOSTED)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError):
      decrypt_personnummer(ciphertext)

  def test_names_the_variable_and_the_way_out_in_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _outside_test_runner(monkeypatch, HOSTED)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError, match=r"PERSONNUMMER_ENCRYPTION_KEY.*local database"):
      encrypt_personnummer("199001019802")

  @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1"])
  def test_uses_the_dev_key_against_a_local_database(self, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _outside_test_runner(monkeypatch, host)
    assert decrypt_personnummer(encrypt_personnummer("199001019802")) == "199001019802"

  def test_never_uses_the_dev_key_in_production_even_against_a_local_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _outside_test_runner(monkeypatch, "127.0.0.1")
    monkeypatch.setattr(settings, "ENV", Environment.production)
    with pytest.raises(PersonnummerEncryptionNotConfiguredError):
      encrypt_personnummer("199001019802")

  def test_uses_a_configured_key_against_a_hosted_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _outside_test_runner(monkeypatch, HOSTED)
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "a-real-key")
    assert decrypt_personnummer(encrypt_personnummer("199001019802")) == "199001019802"

  def test_keeps_the_dev_key_under_the_test_runner_whatever_the_host_says(self, monkeypatch: pytest.MonkeyPatch) -> None:
    _outside_test_runner(monkeypatch, HOSTED)
    monkeypatch.setattr(settings, "ENV", Environment.testing)
    assert decrypt_personnummer(encrypt_personnummer("199001019802")) == "199001019802"


class TestDecryptToleranceForUnencryptedRows:
  def test_passes_a_raw_12_digit_personnummer_through_unchanged(self) -> None:
    # A row stored unencrypted would otherwise be sliced as iv/ciphertext/tag and fail on the tag length.
    assert decrypt_personnummer("190001010000") == "190001010000"

  def test_still_decrypts_genuine_ciphertext(self) -> None:
    assert decrypt_personnummer(encrypt_personnummer("199001019802")) == "199001019802"


class TestExpandPersonnummerTo12:
  # Fixed clock (2026-08-17) so century inference is deterministic.
  now = datetime(2026, 8, 17)

  def test_passes_a_12_digit_value_through_with_the_separator_stripped(self) -> None:
    assert expand_personnummer_to_12("19900101-9802", self.now) == "199001019802"
    assert expand_personnummer_to_12("199001019802", self.now) == "199001019802"

  def test_expands_a_10_digit_value_to_the_most_recent_past_century(self) -> None:
    assert expand_personnummer_to_12("900101-9802", self.now) == "199001019802"
    assert expand_personnummer_to_12("9001019802", self.now) == "199001019802"

  def test_keeps_a_birth_date_earlier_this_century_in_the_2000s(self) -> None:
    assert expand_personnummer_to_12("250101-0025", self.now) == "202501010025"

  def test_treats_a_birth_date_equal_to_today_as_this_century(self) -> None:
    assert expand_personnummer_to_12("260817-0000", self.now) == "202608170000"

  def test_rolls_a_not_yet_reached_date_this_century_back_to_the_1900s(self) -> None:
    assert expand_personnummer_to_12("261231-0000", self.now) == "192612310000"

  def test_subtracts_a_further_century_for_the_over_100_plus_separator(self) -> None:
    assert expand_personnummer_to_12("900101+9802", self.now) == "189001019802"

  def test_strips_the_samordningsnummer_day_offset_for_the_comparison_only(self) -> None:
    assert expand_personnummer_to_12("260877-0000", self.now) == "202608770000"
    assert expand_personnummer_to_12("260878-0000", self.now) == "192608780000"

  def test_returns_none_for_shapes_that_are_neither_10_nor_12_digits(self) -> None:
    assert expand_personnummer_to_12("", self.now) is None
    assert expand_personnummer_to_12("123", self.now) is None
    assert expand_personnummer_to_12("********-9802", self.now) is None
