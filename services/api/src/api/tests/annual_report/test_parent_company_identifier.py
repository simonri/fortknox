"""src/lib/bokslut/arsredovisning/__tests__/parent-company-identifier.test.ts."""

import pytest
from api.annual_report.parent_company_identifier import is_valid_parent_company_identifier


class TestIsValidParentCompanyIdentifier:
  @pytest.mark.parametrize("value", ["556677-8899", "5566778899", "16556677-8899", " 552244-6680 "])
  def test_accepts_swedish_organisationsnummer_with_and_without_the_dash(self, value: str) -> None:
    assert is_valid_parent_company_identifier(value)

  @pytest.mark.parametrize("value", ["850101-1234", "8501011234", "19850101-1234", "198501011234", "20120101-1234"])
  def test_rejects_personnummer_shaped_values_in_both_10_and_12_digit_form(self, value: str) -> None:
    assert not is_valid_parent_company_identifier(value)

  @pytest.mark.parametrize("value", ["CHE-123.456.789", "CHE-123.456.789 MWST", "923 609 016", "HRB 12345", "1234567-8", "12345678", "NL12345678"])
  def test_accepts_foreign_registration_identifiers_as_written_in_the_home_register(self, value: str) -> None:
    assert is_valid_parent_company_identifier(value)

  @pytest.mark.parametrize("value", ["", "   ", "A" * 41, "CHE-123<script>", "-123", "HRB\n12345", "HRB １２３"])
  def test_rejects_empty_over_long_and_control_character_values(self, value: str) -> None:
    assert not is_valid_parent_company_identifier(value)
