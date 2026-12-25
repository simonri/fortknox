"""Port of src/lib/payments/__tests__/bank-account.test.ts (45 cases): the one definition of a payable domestic
bank account, the clearing tables, and the payee errors that name the payee but never the number. Every number is
invented. TestSveaBank and TestSettingsBankBic are ours: Accounted covers those through its callers."""

import re

import pytest
from api.common.error_messages import get_error_message
from api.salary.payment.bank_account import (
  SVEA_BANK_BICS,
  PayeeAccountError,
  describe_payee_account_problems,
  employee_bank_details_remark,
  is_svea_bank_iban,
  is_valid_clearing,
  lookup_bank_by_clearing,
  lookup_bic_by_bank_name,
  lookup_bic_by_clearing,
  mask_payee_account,
  normalize_bank_number,
  payee_account_parts,
  payee_account_problem,
  resolve_domestic_bank_account,
  settings_bank_bic,
  validate_employee_bank_account,
)


def ok(clearing4: str, account_digits: str) -> dict[str, object]:
  return {"ok": True, "clearing4": clearing4, "account_digits": account_digits}


def refused(problem: str) -> dict[str, object]:
  return {"ok": False, "problem": problem}


class TestResolveDomesticBankAccount:
  def test_passes_a_4_digit_clearing_and_account_through_unchanged(self) -> None:
    assert resolve_domestic_bank_account("6000", "1234567") == ok("6000", "1234567")

  def test_carries_the_5th_digit_of_a_swedbank_clearing_as_the_leading_account_digit(self) -> None:
    assert resolve_domestic_bank_account("83271", "123456789") == ok("8327", "1123456789")

  def test_resolves_a_5_digit_clearing_with_a_10_digit_account_into_11_account_digits(self) -> None:
    assert resolve_domestic_bank_account("83279", "1234567890") == ok("8327", "91234567890")

  def test_strips_the_redundant_clearing_prefix_from_an_11_digit_personkonto(self) -> None:
    assert resolve_domestic_bank_account("1708", "17082042825") == ok("1708", "2042825")

  def test_refuses_an_11_digit_account_that_does_not_repeat_the_clearing(self) -> None:
    assert resolve_domestic_bank_account("3300", "19850101234") == refused("account_format")
    assert resolve_domestic_bank_account("83279", "83279123456") == refused("account_format")

  def test_normalizes_hyphens_and_spaces_before_resolving(self) -> None:
    assert resolve_domestic_bank_account("8327-1", "123 456 78-9") == ok("8327", "1123456789")

  def test_never_drops_a_stray_character_and_pays_the_digits_that_remain(self) -> None:
    assert resolve_domestic_bank_account("6000", "12a4567") == refused("account_format")
    assert resolve_domestic_bank_account("60o0", "1234567") == refused("clearing_format")

  def test_refuses_an_invalid_clearing_number(self) -> None:
    assert resolve_domestic_bank_account("123", "1234567") == refused("clearing_format")
    assert resolve_domestic_bank_account("12345", "1234567") == refused("clearing_format")
    assert resolve_domestic_bank_account(None, "1234567") == refused("clearing_format")

  def test_refuses_an_account_that_is_too_short_too_long_or_missing(self) -> None:
    assert resolve_domestic_bank_account("6000", "1234") == refused("account_format")
    assert resolve_domestic_bank_account("6000", "123456789012") == refused("account_format")
    assert resolve_domestic_bank_account("6000", None) == refused("account_format")


class TestPayeeAccountProblem:
  def test_is_none_for_a_pair_that_names_a_payable_account(self) -> None:
    assert payee_account_problem("6000", "1234567") is None
    assert payee_account_problem("83279", "1234567890") is None

  def test_carries_a_5_digit_clearing_with_a_10_digit_account(self) -> None:
    # The LB account field (TK40) is 12 wide (crm#174).
    assert payee_account_problem("83279", "1234567890") is None
    assert payee_account_problem("8327-9", "9612345678") is None

  def test_reports_an_unresolvable_pair_the_same_way_every_generator_does(self) -> None:
    assert payee_account_problem("3300", "19850101234") == "account_format"
    assert payee_account_problem("123", "1234567") == "clearing_format"


class TestPayeeAccountError:
  def test_names_the_payee_and_the_fix_and_never_the_clearing_or_account_number(self) -> None:
    with pytest.raises(PayeeAccountError) as caught:
      payee_account_parts("Lena Lund", "5037", "96123456789")
    error = caught.value
    assert error.payee_name == "Lena Lund"
    assert error.problem == "account_format"
    assert "Lena Lund" in str(error)
    assert "Rätta bankuppgifterna" in str(error)
    # 'ISO 20022' is the only digit run allowed in the text.
    assert not re.search(r"\d{4,}", str(error).replace("ISO 20022", ""))

  def test_returns_the_routing_parts_for_a_payable_pair(self) -> None:
    assert payee_account_parts("Sara Svensson", "83279", "9612345678") == {"clearing4": "8327", "account_digits": "99612345678"}

  @pytest.mark.parametrize("problem", ["clearing_format", "account_format"])
  def test_keeps_the_named_swedish_text_through_get_error_message(self, problem: str) -> None:
    # The GENERATOR_FAILED backstop.
    error = PayeeAccountError("Sara Svensson", problem)  # type: ignore[arg-type]
    assert get_error_message(error, context="salary") == str(error)


class TestDescribePayeeAccountProblems:
  def test_groups_payees_by_problem_into_one_sentence_each(self) -> None:
    text = describe_payee_account_problems(
      [{"name": "Anna Ek", "problem": "clearing_format"}, {"name": "Bo Ek", "problem": "account_format"}, {"name": "Cia Ek", "problem": "clearing_format"}]
    )
    assert "Anna Ek, Cia Ek: clearingnumret är ogiltigt" in text
    assert "Bo Ek: kontonumret är ogiltigt" in text


class TestEmployeeBankDetailsRemark:
  def test_is_none_for_a_payable_pair(self) -> None:
    assert employee_bank_details_remark("Anna Ek", "6000", "1234567") is None
    assert employee_bank_details_remark("Sara Svensson", "8327-9", "9612345678") is None

  def test_says_details_are_missing_when_either_field_is_empty(self) -> None:
    assert employee_bank_details_remark("Anna Ek", None, "1234567") == "Anna Ek: Bankuppgifter saknas (clearingnummer och/eller kontonummer)"
    assert "Bankuppgifter saknas" in (employee_bank_details_remark("Anna Ek", "6000", "") or "")

  def test_names_the_employee_and_the_fix_for_stored_details_that_name_no_payable_account(self) -> None:
    remark = employee_bank_details_remark("Lena Lund", "5037", "96123456789")
    assert remark == "Lena Lund: kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna."
    assert "96123456789" not in remark


class TestNormalizeBankNumber:
  def test_strips_spaces_and_hyphens(self) -> None:
    assert normalize_bank_number("8327-9") == "83279"
    assert normalize_bank_number("1234 5678") == "12345678"

  def test_handles_none(self) -> None:
    assert normalize_bank_number(None) == ""


class TestIsValidClearing:
  def test_accepts_4_digit_clearings(self) -> None:
    assert is_valid_clearing("1234") is True
    assert is_valid_clearing("6000") is True

  def test_accepts_5_digit_swedbank_clearings_starting_with_8(self) -> None:
    assert is_valid_clearing("83279") is True

  def test_rejects_5_digit_clearings_not_starting_with_8(self) -> None:
    assert is_valid_clearing("12345") is False

  def test_rejects_too_short_or_non_numeric(self) -> None:
    assert is_valid_clearing("123") is False
    assert is_valid_clearing("abcd") is False


def codes(clearing: str | None, account: str | None) -> list[str]:
  return [issue.code for issue in validate_employee_bank_account(clearing, account)]


class TestValidateEmployeeBankAccount:
  def test_allows_both_empty(self) -> None:
    # Bank details are optional until a salary run.
    assert validate_employee_bank_account("", "") == []
    assert validate_employee_bank_account(None, None) == []

  def test_accepts_a_valid_4_digit_clearing_and_account_pair(self) -> None:
    assert validate_employee_bank_account("6000", "1234567") == []

  def test_accepts_a_swedbank_clearing_written_with_a_hyphen(self) -> None:
    assert validate_employee_bank_account("8327-9", "1234567") == []

  def test_flags_a_lone_clearing_as_needing_an_account(self) -> None:
    issues = validate_employee_bank_account("6000", "")
    assert "account_required" in [i.code for i in issues]
    assert issues[0].field == "bank_account_number"

  def test_flags_a_lone_account_as_needing_a_clearing(self) -> None:
    assert "clearing_required" in codes("", "1234567")

  def test_flags_a_malformed_clearing(self) -> None:
    assert "clearing_format" in codes("12", "1234567")

  def test_flags_a_malformed_account(self) -> None:
    assert "account_format" in codes("6000", "12")
    assert codes("6000", "12a4567") == ["account_format"]

  def test_accepts_accounts_of_5_to_10_digits(self) -> None:
    assert validate_employee_bank_account("6000", "12345") == []
    assert validate_employee_bank_account("3300", "8501011234") == []
    assert validate_employee_bank_account("83279", "9612345678") == []

  def test_accepts_an_11_digit_account_only_when_it_repeats_the_4_digit_clearing(self) -> None:
    assert validate_employee_bank_account("1708", "17082042825") == []
    issues = validate_employee_bank_account("3300", "19850101234")
    assert len(issues) == 1
    assert (issues[0].field, issues[0].code) == ("bank_account_number", "account_format")
    assert issues[0].message == "Kontonummer måste vara 5-10 siffror, utan clearingnummer"

  def test_judges_the_account_with_its_clearing(self) -> None:
    # 11 digits under a 5-digit clearing is refused.
    assert codes("83279", "83279123456") == ["account_format"]


class TestLookupBankByClearing:
  def test_maps_the_major_unambiguous_ranges(self) -> None:
    assert lookup_bank_by_clearing("5000") == "SEB"
    assert lookup_bank_by_clearing("6789") == "Handelsbanken"
    assert lookup_bank_by_clearing("7123") == "Swedbank"
    assert lookup_bank_by_clearing("3000") == "Nordea"

  def test_maps_a_5_digit_swedbank_clearing_via_its_8xxx_prefix(self) -> None:
    assert lookup_bank_by_clearing("83279") == "Swedbank/Sparbanken"

  def test_returns_none_for_unknown_ranges_rather_than_guessing(self) -> None:
    assert lookup_bank_by_clearing("9999") is None
    assert lookup_bank_by_clearing("123") is None
    assert lookup_bank_by_clearing("") is None


class TestLookupBicByClearing:
  def test_maps_clearing_numbers_to_the_bank_bic(self) -> None:
    assert lookup_bic_by_clearing("5000") == "ESSESESS"
    assert lookup_bic_by_clearing("6789") == "HANDSESS"
    assert lookup_bic_by_clearing("7123") == "SWEDSESS"
    assert lookup_bic_by_clearing("3000") == "NDEASESS"
    assert lookup_bic_by_clearing("1234") == "DABASESX"

  def test_maps_a_5_digit_swedbank_clearing_via_its_8xxx_prefix(self) -> None:
    assert lookup_bic_by_clearing("83279") == "SWEDSESS"

  def test_returns_none_for_unknown_ranges_rather_than_guessing_a_bic(self) -> None:
    assert lookup_bic_by_clearing("9999") is None
    assert lookup_bic_by_clearing("123") is None
    assert lookup_bic_by_clearing("") is None


class TestLookupBicByBankName:
  def test_resolves_banks_outside_the_clearing_table_by_name(self) -> None:
    assert lookup_bic_by_bank_name("Länsförsäkringar") == "ELLFSESS"
    assert lookup_bic_by_bank_name("Skandiabanken") == "SKIASESS"

  def test_matches_on_a_normalized_substring(self) -> None:
    assert lookup_bic_by_bank_name("Danske Bank Sverige") == "DABASESX"
    assert lookup_bic_by_bank_name("  SEB  ") == "ESSESESS"

  def test_returns_none_for_unknown_or_empty_names(self) -> None:
    assert lookup_bic_by_bank_name("Min Lokala Bank") is None
    assert lookup_bic_by_bank_name("") is None
    assert lookup_bic_by_bank_name(None) is None


class TestMaskPayeeAccount:
  def test_keeps_the_clearing_and_the_last_four_account_digits(self) -> None:
    assert mask_payee_account("6000", "123456789") == "6000-****6789"
    assert mask_payee_account("8327-9", "12 345 678") == "83279-****5678"


class TestSveaBank:
  def test_an_iban_with_bank_code_966_is_svea(self) -> None:
    assert is_svea_bank_iban("SE0096600000000000000000") is True
    assert is_svea_bank_iban("SE0050000000000000000966") is False
    assert is_svea_bank_iban("SE009660") is False
    assert is_svea_bank_iban("NO0096600000000000000000") is False

  def test_no_svea_bic_is_ever_derived(self) -> None:
    assert lookup_bic_by_clearing("9660") is None
    assert lookup_bic_by_bank_name("Svea Bank") is None
    assert {"SVEASES1", "SVEASESS"} == SVEA_BANK_BICS


class TestSettingsBankBic:
  def test_the_saved_bic_wins_then_the_clearing_then_the_name(self) -> None:
    settings = {"bic": " HANDSESS ", "clearing_number": "5000", "bank_name": "Nordea"}
    assert settings_bank_bic(settings) == "HANDSESS"
    assert settings_bank_bic({**settings, "bic": "  "}) == "ESSESESS"
    assert settings_bank_bic({**settings, "bic": None, "clearing_number": "9660"}) == "NDEASESS"

  def test_none_when_nothing_names_a_bank(self) -> None:
    assert settings_bank_bic({}) is None
    assert settings_bank_bic({"bic": None, "clearing_number": None, "bank_name": "Min Lokala Bank"}) is None
