"""The cases of src/lib/import/__tests__/sie-parser.test.ts about validateSIEFile and getEffectiveOpeningBalances."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.effective_balances import get_effective_opening_balances, has_opening_balance_voucher_candidate
from api.sie.file_validation import validate_sie_file
from api.sie.parser import parse_sie_file
from api.tests.import_export.sie_files import BALANCES, HEAD, SIE4, UNBALANCED, VOUCHERS, sie


def validate(content: str, **options: Any) -> dict[str, Any]:
  return validate_sie_file(parse_sie_file(content), **options)


def warned(content: str, words: str) -> list[str]:
  return [warning for warning in validate(content)["warnings"] if words in warning]


class TestValidation:
  def test_a_complete_file_is_valid(self) -> None:
    result = validate(VOUCHERS)
    assert (result["valid"], result["errors"]) == (True, [])

  def test_an_unbalanced_voucher_is_an_error(self) -> None:
    result = validate(UNBALANCED)
    assert result["valid"] is False
    assert any("balanserar inte" in error for error in result["errors"])

  def test_a_file_without_a_year_is_not_valid(self) -> None:
    result = validate(sie(*SIE4, '#KONTO 1510 "Kund"'))
    assert result["valid"] is False
    assert any("#RAR" in error for error in result["errors"])

  def test_counts_the_vouchers_whose_text_the_exporter_had_already_lost_letters_of(self) -> None:
    lost = [
      '#VER A 1 20240115 "F\ufffdrs\ufffdljning januari"',
      "{",
      "#TRANS 1930 {} 100.00",
      '#TRANS 3001 {} -100.00 20240115 "Int\ufffdkt"',
      "}",
      '#VER A 2 20240116 "Bankavgift"',
      "{",
      "#TRANS 1930 {} -10.00",
      "#TRANS 3001 {} 10.00",
      "}",
    ]
    [warning] = warned(sie(*HEAD, *lost), "saknas redan i filen")
    assert warning.startswith("1 verifikation har")
    assert warned(VOUCHERS, "saknas redan i filen") == []

  def test_an_account_only_a_balance_names_is_not_undefined(self) -> None:
    content = sie(*HEAD, '#KONTO 1510 "Kundfordringar"', "#IB 0 9999 50000.00")
    assert "9999" in [account["number"] for account in parse_sie_file(content)["accounts"]]
    assert [warning for warning in warned(content, "9999") if "not defined" in warning] == []

  def test_warns_of_opening_balances_that_do_not_balance(self) -> None:
    assert len(warned(sie(*HEAD, "#IB 0 1510 50000.00"), "Ingående balanser balanserar inte")) == 1
    assert warned(BALANCES, "Ingående balanser balanserar inte") == []

  @pytest.mark.parametrize(("chart", "warnings"), [("EUBAS97", 0), ("NE2007", 1)])
  def test_eubas97_is_a_bas_chart(self, chart: str, warnings: int) -> None:
    assert len(warned(sie(*HEAD, f"#KPTYP {chart}"), "inte BAS-baserad")) == warnings


class TestResultNeverMovedToEquity:
  """A finished year that leaves its result on classes 3-8: the years after it derive their IB without it."""

  SALE = ('#VER A 1 20240401 "Försäljning"', "{", "#TRANS 1930 {} 97.00", "#TRANS 3001 {} -97.00", "}")
  TRANSFER = ('#VER A 2 20250228 "Omföring av årets resultat"', "{", "#TRANS 8999 {} 97.00", "#TRANS 2099 {} -97.00", "}")
  WORDS = "omföring av årets resultat"

  def test_warns_and_does_not_refuse(self) -> None:
    content = sie(*SIE4, "#RAR 0 20240301 20250228", *self.SALE)
    [warning] = warned(content, self.WORDS)
    assert "97.00 kr" in warning
    assert validate(content)["valid"] is True

  def test_is_silent_when_the_file_has_the_transfer(self) -> None:
    assert warned(sie(*SIE4, "#RAR 0 20240301 20250228", *self.SALE, *self.TRANSFER), self.WORDS) == []

  def test_is_silent_for_a_year_that_is_not_over(self) -> None:
    sale = [record.replace("20240401", "20990401") for record in self.SALE]
    assert warned(sie(*SIE4, "#RAR 0 20990101 20991231", *sale), self.WORDS) == []


class TestDerivedOpeningBalance:
  """Issue #675: a file without #IB 0 has its opening balance in last year's #UB."""

  NO_IB = sie(
    *HEAD,
    "#RAR -1 20230101 20231231",
    '#KONTO 1930 "Företagskonto"',
    '#KONTO 2010 "Eget kapital"',
    "#IB -1 1930 9483.08",
    "#UB 0 1930 160406.00",
    "#UB -1 1930 37400.78",
    "#UB -1 2010 -37400.78",
  )
  STATED = ("#IB 0 1930 37400.78", "#IB 0 2010 -37400.78")

  @staticmethod
  def effective(*lines: str) -> tuple[list[tuple[str, Decimal]], bool]:
    found = get_effective_opening_balances(parse_sie_file(sie(*lines)))
    assert all(balance["yearIndex"] == 0 for balance in found["balances"])
    return [(balance["account"], balance["amount"]) for balance in found["balances"]], found["derivedFromPriorYearUB"]

  def test_is_last_years_ub_and_never_last_years_ib(self) -> None:
    assert self.effective(self.NO_IB) == ([("1930", Decimal("37400.78")), ("2010", Decimal("-37400.78"))], True)

  def test_the_ib_the_file_states_is_used_as_it_stands(self) -> None:
    assert self.effective(self.NO_IB, *self.STATED) == ([("1930", Decimal("37400.78")), ("2010", Decimal("-37400.78"))], False)

  @pytest.mark.parametrize(
    ("head", "credit", "candidate"),
    [
      ('#VER A 1 20240101 "Ingående balans"', "2010", True),
      ('#VER A 1 20240101 "Insättning aktiekapital ingående balans"', "2081", False),
      ('#VER A 1 20240101 "Ingående balans"', "3001", False),
      ('#VER A 1 20240315 "Ingående balans"', "2010", False),
    ],
    ids=["opening voucher", "share capital", "result account", "another day"],
  )
  def test_a_voucher_that_is_the_opening_balance_replaces_it(self, head: str, credit: str, candidate: bool) -> None:
    voucher = [head, "{", "#TRANS 1930 {} 1000.00", f"#TRANS {credit} {{}} -1000.00", "}"]
    assert has_opening_balance_voucher_candidate(parse_sie_file(sie(self.NO_IB, *voucher))) is candidate
    balances, derived = self.effective(self.NO_IB, *voucher)
    assert (len(balances), derived) == ((0, False) if candidate else (2, True))

  def test_result_accounts_open_at_zero(self) -> None:
    balances, _ = self.effective(self.NO_IB, "#UB -1 3001 -5000.00")
    assert [account for account, _ in balances] == ["1930", "2010"]

  def test_there_is_none_in_a_first_year(self) -> None:
    assert self.effective(*HEAD, "#IB -1 1930 9483.08", "#UB 0 1930 160406.00") == ([], False)

  def test_carries_the_quantity_along(self) -> None:
    parsed = parse_sie_file(self.NO_IB.replace("#UB -1 1930 37400.78", "#UB -1 1930 37400.78 5"))
    assert get_effective_opening_balances(parsed)["balances"][0]["quantity"] == 5

  def test_the_validation_tells_of_it_when_the_import_brings_the_ib(self) -> None:
    """crm#1294."""
    words = "härleds från föregående års utgående balans"
    assert validate(self.NO_IB)["valid"] is True
    assert len(warned(self.NO_IB, words)) == 1
    assert any(words in warning for warning in validate(self.NO_IB, import_opening_balances=True)["warnings"])
    assert not any("härleds" in warning for warning in validate(self.NO_IB, import_opening_balances=False)["warnings"])
    assert warned(sie(self.NO_IB, *self.STATED), words) == []

  def test_the_validation_asks_whether_it_balances(self) -> None:
    [warning] = warned(sie(*HEAD, "#UB -1 1930 37400.78"), "balanserar inte")
    assert "37400.78" in warning
