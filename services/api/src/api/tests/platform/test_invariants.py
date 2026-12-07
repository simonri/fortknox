"""Ports of src/lib/invariants/__tests__/{formats,org-number,uuid}.test.ts.

The owner rules org-number.ts reads (Luhn, the entity-type rule, the personnummer century) may be stubs until their
modules land: the `owner_rules` fixture stands in for them with the TS definitions while they are
(org_number_owner_rules) and steps aside as soon as the owner's real function answers.
"""

import pytest
from api.common import utils
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE, account_class, is_account_number
from api.common.invariants.fiscal_year import FISCAL_YEAR_RE, is_fiscal_year
from api.common.invariants.iso_date import ISO_DATE_RE, is_iso_date_shaped, is_sane_date_string
from api.common.invariants.org_number import (
  FilingIdentityError,
  format_org_number_display,
  has_invalid_org_number_check_digit,
  is_legal_person_org_number,
  is_org_number_shaped,
  is_valid_org_number,
  normalize_org_number,
  org_number_key,
  party_org_key,
  registration_number_key,
  same_org_number,
  same_registration,
  strip_org_number_formatting,
  swedish_number_kind,
  to_redovisare12,
)
from api.common.invariants.uuid import UUID_PATTERN, is_uuid
from api.tests.platform.org_number_owner_rules import install_owner_rules, luhn_validate

AB_10 = "5560125790"
EF_10 = "8001011231"


@pytest.fixture
def owner_rules(monkeypatch: pytest.MonkeyPatch) -> None:
  install_owner_rules(monkeypatch)


# ── formats.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestAccountNumber:
  def test_accepts_exactly_four_digits_as_a_string(self) -> None:
    assert is_account_number("1930")
    assert is_account_number("0000")

  def test_rejects_anything_else(self) -> None:
    for value in ("193", "19300", "19a0", " 1930", "", None):
      assert not is_account_number(value)

  def test_reads_the_bas_account_class_off_the_leading_digit(self) -> None:
    assert account_class("1930") == 1
    assert account_class("2440") == 2
    assert account_class("3001") == 3
    assert account_class("8910") == 8
    assert account_class("nope") is None


class TestIsoDate:
  def test_shape_check_accepts_the_right_shape_including_impossible_dates(self) -> None:
    assert is_iso_date_shaped("2026-01-31")
    assert is_iso_date_shaped("2026-02-31")
    assert not is_iso_date_shaped("2026-1-31")
    assert not is_iso_date_shaped("31/01/2026")
    assert not is_iso_date_shaped(None)

  def test_sane_check_rejects_impossible_and_out_of_range_dates(self) -> None:
    assert is_sane_date_string("2026-01-31")
    for value in ("2026-02-31", "2024-13-40", "202403-02-05", "1899-12-31", "2101-01-01"):
      assert not is_sane_date_string(value)

  def test_is_the_same_function_utils_re_exports_not_a_second_copy(self) -> None:
    assert utils.is_sane_date_string is is_sane_date_string


class TestFiscalYear:
  def test_accepts_a_four_digit_year_in_range(self) -> None:
    assert is_fiscal_year("2026")
    assert is_fiscal_year(2026)
    assert is_fiscal_year("1900")

  def test_rejects_out_of_range_and_wrong_shapes(self) -> None:
    for value in ("1899", "2201", "26", "", None):
      assert not is_fiscal_year(value)


class TestTheDeliberateRegexCollision:
  def test_account_number_and_fiscal_year_share_a_pattern_but_not_a_rule(self) -> None:
    assert ACCOUNT_NUMBER_RE == FISCAL_YEAR_RE
    assert is_account_number("1930")
    assert is_fiscal_year("1930")
    assert not is_fiscal_year("0000")
    assert is_account_number("0000")

  def test_the_iso_date_pattern_is_not_the_four_digit_pattern(self) -> None:
    assert ISO_DATE_RE != ACCOUNT_NUMBER_RE


# ── org-number.test.ts ───────────────────────────────────────────────────────────────────────────────────────


class TestStripOrgNumberFormatting:
  def test_removes_hyphens_and_spaces_nothing_else(self) -> None:
    assert strip_org_number_formatting("556012-5790") == AB_10
    assert strip_org_number_formatting("556012 5790") == AB_10
    assert strip_org_number_formatting(" 556012 - 5790 ") == AB_10
    # Letters are preserved so the caller's shape check can reject them.
    assert strip_org_number_formatting("5560125790x") == "5560125790x"


@pytest.mark.usefixtures("owner_rules")
class TestTheOneReducer:
  def test_normalize_accepts_what_the_key_reads_and_no_12_digit_value_without_a_century(self) -> None:
    other_prefix = f"83{AB_10}"
    assert normalize_org_number(other_prefix) is None
    assert org_number_key(other_prefix) is None
    assert is_org_number_shaped(other_prefix) is False
    assert has_invalid_org_number_check_digit(other_prefix) is False
    assert format_org_number_display(other_prefix) == other_prefix

  def test_takes_a_plus_only_where_a_personnummer_has_it(self) -> None:
    assert strip_org_number_formatting("250175+0112") == "2501750112"
    assert strip_org_number_formatting("+46701234567") == "+46701234567"
    assert org_number_key("+4670123456") is None


class TestSameOrgNumber:
  @pytest.mark.parametrize(
    ("a", "b"),
    [("556012-5790", AB_10), ("165560125790", AB_10), ("16556012-5790", "556012 5790"), ("198003740118", "800374-0118"), ("BE0123456789", "be 0123456789")],
  )
  def test_are_one_number(self, a: str, b: str) -> None:
    assert same_org_number(a, b) is True

  @pytest.mark.parametrize(
    ("a", "b"),
    [("BE0123456789", "FR0123456789"), ("NO123456789", "DK123456789"), (f"83{AB_10}", AB_10), (AB_10, "5560125791"), (None, None), ("", ""), (AB_10, None)],
  )
  def test_are_not(self, a: str | None, b: str | None) -> None:
    assert same_org_number(a, b) is False


class TestPartyOrgKey:
  def test_is_the_10_digit_key_of_a_swedish_number_and_the_letters_and_digits_of_any_other(self) -> None:
    assert party_org_key("165560125790") == AB_10
    assert party_org_key("be 0123.456.789") == "BE0123456789"
    assert party_org_key(f"83{AB_10}") == f"83{AB_10}"

  def test_is_none_when_there_is_no_number_at_all(self) -> None:
    assert party_org_key(None) is None
    assert party_org_key("") is None
    assert party_org_key(" - ") is None


class TestSwedishNumberKind:
  @pytest.mark.parametrize(
    ("raw", "kind"),
    [
      (AB_10, "legal_person"),
      ("556012-5790", "legal_person"),
      ("165560125790", "legal_person"),
      ("16556012-5790", "legal_person"),
      ("8003740118", "person"),
      ("800374-0118", "person"),
      ("800374+0118", "person"),
      ("198003740118", "person"),
      ("19800374-0118", "person"),
      ("188003740118", "person"),
      ("208003740118", "person"),
      # A century that belongs to the other kind of number.
      ("168003740118", "none"),
      ("195560125790", "none"),
      # Month 00, month 13, day 00, day 32.
      ("8000011230", "none"),
      ("8013011237", "none"),
      ("8001001236", "none"),
      ("8001321234", "none"),
      # A VAT number typed as an org number, a foreign number, nothing.
      ("556012579001", "none"),
      ("BE5560125790", "none"),
      ("12345", "none"),
      ("", "none"),
      (None, "none"),
    ],
  )
  def test_kind(self, raw: str | None, kind: str) -> None:
    assert swedish_number_kind(raw) == kind

  def test_needs_no_check_digit_a_mistyped_personnummer_is_still_a_person(self) -> None:
    assert swedish_number_kind("8003740119") == "person"

  def test_is_legal_person_org_number_reads_the_same_test(self) -> None:
    assert is_legal_person_org_number("165560125790") is True
    assert is_legal_person_org_number("BE5560125790") is False
    assert is_legal_person_org_number("8003740118") is False


@pytest.mark.usefixtures("owner_rules")
class TestNormalizeOrgNumber:
  def test_accepts_the_forms_users_actually_type(self) -> None:
    assert normalize_org_number(AB_10) == AB_10
    assert normalize_org_number("556012-5790") == AB_10
    assert normalize_org_number("556012 5790") == AB_10

  def test_strips_the_century_prefix_from_the_12_digit_form(self) -> None:
    assert normalize_org_number("165560125790") == AB_10
    assert normalize_org_number("198001011231") == EF_10
    assert normalize_org_number("19800101-1231") == EF_10

  def test_rejects_wrong_length_non_digits_and_a_bad_check_digit(self) -> None:
    for value in ("55601257", "5560125790x", "5560125791", "", None):
      assert normalize_org_number(value) is None


@pytest.mark.usefixtures("owner_rules")
class TestShapeVersusCheckDigit:
  def test_separates_wrong_format_from_wrong_last_digit(self) -> None:
    assert is_org_number_shaped("5560125791")
    assert not is_valid_org_number("5560125791")
    assert has_invalid_org_number_check_digit("5560125791")
    # Wrong shape is not a check-digit problem.
    assert not has_invalid_org_number_check_digit("55601")
    # A valid number is neither.
    assert not has_invalid_org_number_check_digit(AB_10)


class TestOrgNumberKey:
  def test_reduces_every_spelling_of_the_same_identity_to_10_digits(self) -> None:
    for value in (AB_10, "556012-5790", "556012 5790", "165560125790", "16556012-5790", " 556012 - 5790 "):
      assert org_number_key(value) == AB_10
    assert org_number_key("19800101-1231") == EF_10
    assert org_number_key("198001011231") == EF_10

  def test_keeps_a_vat_number_typed_into_the_org_field_out_of_the_key_space(self) -> None:
    for value in ("556012579001", "SE556012579001", "SE 556012-5790 01"):
      assert org_number_key(value) is None

  def test_does_not_strip_letters_a_foreign_10_digit_registration_is_not_a_swedish_number(self) -> None:
    assert org_number_key("BE0123456789") is None
    assert org_number_key("SE5560125790") is None

  @pytest.mark.usefixtures("owner_rules")
  def test_does_not_check_the_luhn_digit(self) -> None:
    assert org_number_key("5560125791") == "5560125791"
    assert normalize_org_number("5560125791") is None

  def test_returns_none_for_anything_not_org_number_shaped(self) -> None:
    for value in ("DK12345678", "12345", "12345678901", "", None):
      assert org_number_key(value) is None


class TestRegistrationNumberKey:
  def test_keys_a_sole_traders_16_digit_tic_number_to_the_stored_personnummer(self) -> None:
    # crm#68: the BankID picker listed the owner's own firm as new because 1982010223430001 was compared raw with the
    # stored 8201022343.
    assert registration_number_key("1982010223430001") == "8201022343"
    assert registration_number_key("2002010112360002") == "0201011236"

  def test_keys_every_other_shape_exactly_as_org_number_key(self) -> None:
    for raw in ("5560125790", "556012-5790", "165560125790", "198001011231", "556012579001", "BE0123456789", ""):
      assert registration_number_key(raw) == org_number_key(raw)

  def test_does_not_strip_an_arbitrary_16_digit_number(self) -> None:
    assert registration_number_key("5560125790000001") is None

  def test_returns_none_for_missing_input(self) -> None:
    assert registration_number_key(None) is None


class TestSameRegistration:
  def test_tells_two_registrations_of_one_sole_trader_apart_by_the_serial(self) -> None:
    assert same_registration("2002010112360001", "2002010112360002") is False
    assert same_registration("2002010112360002", "2002010112360002") is True
    assert same_registration("200201011236 0002", "2002010112360002") is True
    # A century apart: two people with the same ten digits.
    assert same_registration("1902010112360001", "2002010112360001") is False

  def test_does_not_take_a_number_without_the_serial_for_one_with_it(self) -> None:
    assert same_registration("2002010112360001", "0201011236") is False
    assert same_registration("200201011236", "0201011236") is True

  def test_reads_any_other_number_in_any_written_form_as_registration_number_key_does(self) -> None:
    assert same_registration("5560125790", "165560125790") is True
    assert same_registration("556012-5790", "5560125790") is True
    assert same_registration("5560125790", "5566778899") is False

  def test_is_never_true_for_a_side_with_nothing_readable_on_it(self) -> None:
    assert same_registration(None, None) is False
    assert same_registration(None, "5560125790") is False
    assert same_registration("", "") is False
    assert same_registration("BE0123456789", "BE0123456789") is False


class TestFormatOrgNumberDisplay:
  def test_renders_nnnnnn_nnnn_from_any_accepted_input_form(self) -> None:
    assert format_org_number_display(AB_10) == "556012-5790"
    assert format_org_number_display("556012 5790") == "556012-5790"
    assert format_org_number_display("165560125790") == "556012-5790"

  def test_passes_through_anything_that_is_not_org_number_shaped(self) -> None:
    assert format_org_number_display("nonsense") == "nonsense"
    assert format_org_number_display("") == ""


@pytest.mark.usefixtures("owner_rules")
class TestToRedovisare12:
  def test_prefixes_16_for_aktiebolag(self) -> None:
    assert to_redovisare12(AB_10, "aktiebolag") == "165560125790"
    assert to_redovisare12("556012-5790", "aktiebolag") == "165560125790"

  def test_prefixes_the_century_for_enskild_firma(self) -> None:
    # 80 is above the current two-digit year, so it belongs to the 1900s.
    assert to_redovisare12(EF_10, "enskild_firma") == "198001011231"

  def test_passes_an_already_12_digit_value_through_untouched(self) -> None:
    assert to_redovisare12("165560125790", "aktiebolag") == "165560125790"

  def test_accepts_spaces_which_the_previous_hyphen_only_strip_did_not(self) -> None:
    assert to_redovisare12("556012 5790", "aktiebolag") == "165560125790"

  def test_throws_on_a_length_it_cannot_interpret(self) -> None:
    with pytest.raises(FilingIdentityError, match="Ogiltigt organisationsnummer"):
      to_redovisare12("55601", "aktiebolag")

  def test_stays_permissive_about_the_check_digit(self) -> None:
    assert to_redovisare12("5560125791", "aktiebolag") == "165560125791"

  def test_prefixes_16_for_an_ideell_forening_like_every_other_juridisk_person(self) -> None:
    # 8-series org numbers are issued by Skatteverket to föreningar; they must never be read as a personnummer century.
    assert to_redovisare12("814433-4458", "ideell_forening") == "168144334458"


class TestOwnerRulesStandIn:
  def test_the_stand_in_luhn_is_the_ts_rule(self) -> None:
    """The fixture's Luhn is checked against the two real-shaped numbers the TS tests are built on."""
    assert luhn_validate(AB_10) and luhn_validate(EF_10)
    assert not luhn_validate("5560125791")
    assert not luhn_validate("5")


# ── uuid.test.ts ────────────────────────────────────────────────────────────────────────────────────────────


class TestUuid:
  def test_accepts_lower_and_upper_case_hex_layouts(self) -> None:
    assert is_uuid("123e4567-e89b-12d3-a456-426614174000")
    assert is_uuid("123E4567-E89B-12D3-A456-426614174000")
    assert UUID_PATTERN.search("00000000-0000-0000-0000-000000000000")

  def test_rejects_anything_that_is_not_exactly_the_8_4_4_4_12_shape(self) -> None:
    for value in (
      "123e4567e89b12d3a456426614174000",
      "123e4567-e89b-12d3-a456-42661417400",
      "123e4567-e89b-12d3-a456-426614174000,x.eq.1",
      " 123e4567-e89b-12d3-a456-426614174000",
      "",
    ):
      assert not is_uuid(value)

  def test_narrows_non_strings_to_false(self) -> None:
    assert not is_uuid(None)
    assert not is_uuid(42)
