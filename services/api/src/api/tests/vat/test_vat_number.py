"""src/lib/vat/__tests__/vat-number.test.ts: the Swedish VAT registration number."""

from api.vat.vat_number import derive_swedish_vat_number, is_valid_swedish_vat_number, normalize_vat_number, vat_registered_without_org_number


class TestVatRegisteredWithoutOrgNumber:
  def test_is_true_only_for_a_vat_registered_company_with_no_number(self) -> None:
    assert vat_registered_without_org_number(True, None) is True
    assert vat_registered_without_org_number(True, "  ") is True
    assert vat_registered_without_org_number(True, "556677-8899") is False

  def test_leaves_the_number_optional_without_vat_registration(self) -> None:
    assert vat_registered_without_org_number(False, None) is False
    assert vat_registered_without_org_number(None, None) is False


class TestNormalizeVatNumber:
  def test_uppercases_and_strips_spaces_and_hyphens(self) -> None:
    assert normalize_vat_number("se 556123-4567 01") == "SE556123456701"

  def test_leaves_an_already_canonical_number_unchanged(self) -> None:
    assert normalize_vat_number("SE556123456701") == "SE556123456701"


class TestIsValidSwedishVatNumber:
  def test_accepts_se_followed_by_exactly_12_digits(self) -> None:
    assert is_valid_swedish_vat_number("SE556123456701") is True

  def test_rejects_se_followed_by_14_digits(self) -> None:
    # The century was not dropped.
    assert is_valid_swedish_vat_number("SE19900101123401") is False

  def test_rejects_lowercase_and_spaced_input(self) -> None:
    # It must be normalised first.
    assert is_valid_swedish_vat_number("se556123456701") is False
    assert is_valid_swedish_vat_number("SE 556123 4567 01") is False
    assert is_valid_swedish_vat_number("SE556123456701\n") is False

  def test_rejects_a_non_se_prefix(self) -> None:
    assert is_valid_swedish_vat_number("DE123456789") is False


class TestDeriveSwedishVatNumber:
  def test_derives_from_a_10_digit_aktiebolag_org_number(self) -> None:
    # 5561234567 is a valid-Luhn organisationsnummer, used as-is + 01.
    assert derive_swedish_vat_number("5561234567") == "SE556123456701"

  def test_accepts_hyphen_formatted_org_numbers(self) -> None:
    assert derive_swedish_vat_number("556123-4567") == "SE556123456701"

  def test_drops_the_century_from_a_12_digit_personnummer(self) -> None:
    assert derive_swedish_vat_number("198501010006") == "SE850101000601"

  def test_derives_from_a_10_digit_personnummer_as_is(self) -> None:
    assert derive_swedish_vat_number("850101-0006") == "SE850101000601"

  def test_returns_none_for_a_structurally_invalid_identity(self) -> None:
    # A wrong Luhn check digit.
    assert derive_swedish_vat_number("1234567890") is None

  def test_returns_none_for_empty_input(self) -> None:
    assert derive_swedish_vat_number("") is None
    assert derive_swedish_vat_number(None) is None

  def test_never_produces_an_se_and_14_digits_value_from_a_12_digit_personnummer(self) -> None:
    derived = derive_swedish_vat_number("198501010006")
    assert derived is not None
    assert is_valid_swedish_vat_number(derived)
