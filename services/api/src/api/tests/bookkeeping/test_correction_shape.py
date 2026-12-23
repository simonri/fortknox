"""Port of src/lib/core/bookkeeping/__tests__/correction-shape.test.ts (9 cases)."""

from typing import Any

from api.bookkeeping.correction_shape import negates_original


def L(account_number: str, debit: float | str, credit: float | str) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": debit, "credit_amount": credit}


# A bank fee: D 6570 / C 1930 (crm#1397).
FEE = [L("6570", 100, 0), L("1930", 0, 100)]


class TestNegatesOriginal:
  def test_is_true_for_the_original_with_debit_and_credit_swapped_what_the_storno_already_posts(self) -> None:
    assert negates_original([L("6570", 0, 100), L("1930", 100, 0)], FEE) is True

  def test_is_true_however_the_swapped_amounts_are_split_over_lines(self) -> None:
    assert negates_original([L("6570", 0, 60), L("6570", 0, 40), L("1930", 100, 0)], FEE) is True

  def test_reads_string_amounts_from_posted_lines_and_ignores_ore_noise(self) -> None:
    posted = [L("6570", "100.00", "0"), L("1930", "0", "100.00")]
    assert negates_original([L("6570", 0, 100.001), L("1930", 100.001, 0)], posted) is True

  def test_rounds_an_exact_half_ore_with_round_ore_like_the_other_rattelse_checks(self) -> None:
    """1.005 is 1.01."""
    posted = [L("6570", "1.01", "0"), L("1930", "0", "1.01")]
    assert negates_original([L("6570", 0, 1.005), L("1930", 1.005, 0)], posted) is True

  def test_is_false_for_the_original_itself(self) -> None:
    assert negates_original(FEE, FEE) is False

  def test_is_false_for_a_real_correction_another_account(self) -> None:
    assert negates_original([L("6590", 100, 0), L("1930", 0, 100)], FEE) is False

  def test_is_false_for_a_real_correction_another_amount(self) -> None:
    assert negates_original([L("6570", 0, 50), L("1930", 50, 0)], FEE) is False

  def test_is_false_when_the_swapped_lines_also_move_a_third_account(self) -> None:
    assert negates_original([L("6570", 0, 100), L("1930", 80, 0), L("2640", 20, 0)], FEE) is False

  def test_is_false_for_an_original_that_nets_to_zero_on_every_account(self) -> None:
    net_zero = [L("1930", 100, 0), L("1930", 0, 100)]
    assert negates_original(net_zero, net_zero) is False
