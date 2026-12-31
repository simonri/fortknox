"""The org number the lookup boundary accepts (port of src/lib/company-lookup/__tests__/normalize-org-number.test.ts). The rule is
api.common.invariants.org_number's, which normalize-org-number.ts re-exported."""

from api.common.invariants.org_number import normalize_org_number


class TestNormalizeOrgNumber:
  def test_accepts_valid_10_digit_ab_org_numbers(self) -> None:
    # Volvo's.
    for raw in ("5560125790", "556012-5790", " 556012-5790 "):
      assert normalize_org_number(raw) == "5560125790", raw

  def test_strips_the_century_prefix_from_12_digit_input_and_returns_the_10_digit_canonical(self) -> None:
    assert normalize_org_number("165560125790") == "5560125790"
    assert normalize_org_number("198001011231") == "8001011231"
    assert normalize_org_number("19800101-1231") == "8001011231"

  def test_accepts_valid_10_digit_personnummer_style_org_numbers(self) -> None:
    assert normalize_org_number("8001011231") == "8001011231"
    assert normalize_org_number("800101-1231") == "8001011231"

  def test_rejects_luhn_invalid_org_numbers(self) -> None:
    # Volvo's with the last digit changed, and with two adjacent digits swapped.
    for raw in ("5560125791", "556012-5791", "5506125790"):
      assert normalize_org_number(raw) is None, raw

  def test_rejects_wrong_lengths_and_non_digit_content(self) -> None:
    for raw in ("", "abc123", "12345", "12345678901", "1234567890123"):
      assert normalize_org_number(raw) is None, raw

  def test_returns_none_for_missing_input(self) -> None:
    assert normalize_org_number(None) is None
