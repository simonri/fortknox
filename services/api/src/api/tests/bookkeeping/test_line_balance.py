"""Port of src/lib/bookkeeping/__tests__/line-balance.test.ts (also web: apps/web/src/lib/bookkeeping/line-balance.test.ts)."""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.line_balance import LineBalance, line_balance, stored_line_amount


def debit(amount: Any) -> dict[str, Any]:
  return {"debit_amount": amount}


def credit(amount: Any) -> dict[str, Any]:
  return {"credit_amount": amount}


def d(value: str) -> Decimal:
  return Decimal(value)


class TestLineBalance:
  def test_balances_when_debits_equal_credits_above_zero(self) -> None:
    assert line_balance([debit(100), credit(60), credit(40)]) == LineBalance(Decimal(100), Decimal(100), Decimal(0), True)

  def test_reports_the_difference_with_its_sign(self) -> None:
    over, under = line_balance([debit(100), credit(d("90.5"))]), line_balance([debit(d("90.5")), credit(100)])
    assert (over.difference, over.balanced) == (d("9.5"), False)
    assert (under.difference, under.balanced) == (d("-9.5"), False)

  def test_an_empty_entry_has_no_difference_and_does_not_balance(self) -> None:
    # Hard rule 3: both sides above zero.
    assert line_balance([]) == LineBalance(Decimal(0), Decimal(0), Decimal(0), False)
    zero = line_balance([debit(0), credit(0)])
    assert (zero.difference, zero.balanced) == (0, False)

  def test_sums_without_float_drift(self) -> None:
    result = line_balance([debit(0.1), debit(0.2), credit(0.3)])
    assert (result.total_debit, result.difference, result.balanced) == (d("0.3"), 0, True)
    assert line_balance([debit(33.33), debit(33.33), debit(33.34), credit(100)]).balanced is True

  def test_answers_for_the_amounts_the_lines_store_each_line_in_whole_ore(self) -> None:
    # Raw sums balance; the engine stores 100,00 + 100,00 against 200,01.
    assert line_balance([debit(100.004), debit(100.004), credit(200.01)]) == LineBalance(Decimal(200), d("200.01"), d("-0.01"), False)
    # Raw sums miss by a fifth of an öre; the stored amounts balance.
    assert line_balance([debit(100.004), debit(100.004), credit(200)]).balanced is True

  def test_takes_a_half_ore_as_round_ore_does(self) -> None:
    assert line_balance([debit(1.005), credit(1.01)]).balanced is True
    assert line_balance([debit(1.005), credit(1)]).balanced is False

  def test_reads_a_forms_text_amounts_and_treats_an_empty_one_as_0(self) -> None:
    result = line_balance([{"debit_amount": "125.50", "credit_amount": ""}, {"debit_amount": "", "credit_amount": "125.5"}])
    assert (result.total_debit, result.total_credit, result.balanced) == (d("125.5"), d("125.5"), True)

  def test_treats_a_missing_or_unreadable_amount_as_0(self) -> None:
    assert line_balance([debit(None), {}, debit("x"), debit(math.nan), debit(10), credit(10)]).balanced is True


@pytest.mark.parametrize(("amount", "stored"), [(10.075, "10.08"), (1.005, "1.01"), ("12.345", "12.35"), (None, "0")])
def test_stored_line_amount_is_the_amount_to_the_ore_an_exact_half_up(amount: Any, stored: str) -> None:
  assert stored_line_amount(amount) == d(stored)
