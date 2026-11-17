"""lib/bookkeeping/__tests__/slp-lines.test.ts: the SLP rate, the 7410-7419 range and the 7533/2514 pair."""

from decimal import Decimal

from api.bookkeeping.slp_lines import SLP_RATE, generate_slp_lines, is_slp_pension_account


def test_slp_rate_is_the_statutory_24_26_percent() -> None:
  assert SLP_RATE == 0.2426


def test_is_slp_pension_account_accepts_the_whole_7410_7419_range() -> None:
  for i in range(10):
    assert is_slp_pension_account(f"741{i}") is True


def test_is_slp_pension_account_rejects_everything_outside_the_range() -> None:
  for account in ["7400", "7420", "7533", "2514", "6200", "741", "74100", "", "7410\n"]:
    assert is_slp_pension_account(account) is False


def test_builds_the_7533_debit_2514_credit_pair_at_24_26_percent() -> None:
  # Avanza case: 10 000 kr premie.
  lines = generate_slp_lines(10000)
  assert len(lines) == 2
  debit, credit = lines
  assert debit["account_number"] == "7533"
  assert debit["debit_amount"] == 2426
  assert debit["credit_amount"] == 0
  assert credit["account_number"] == "2514"
  assert credit["credit_amount"] == 2426
  assert credit["debit_amount"] == 0
  assert debit["line_description"] == "Särskild löneskatt på pensionskostnader (24,26 %)"


def test_nets_to_zero() -> None:
  lines = generate_slp_lines(1234.56)
  debit_total = sum(line["debit_amount"] for line in lines)
  credit_total = sum(line["credit_amount"] for line in lines)
  assert debit_total == credit_total
  assert debit_total > 0


def test_rounds_to_ore_with_math_round_semantics() -> None:
  # 1000.01 x 0.2426 = 242.602426 -> 242.60
  assert generate_slp_lines(1000.01)[0]["debit_amount"] == Decimal("242.6")
  # 103 x 0.2426 = 24.9878 -> 24.99
  assert generate_slp_lines(103)[0]["debit_amount"] == Decimal("24.99")


def test_returns_nothing_for_zero_and_negative_bases() -> None:
  assert generate_slp_lines(0) == []
  assert generate_slp_lines(-5000) == []


def test_returns_nothing_when_rounding_produces_a_zero_amount() -> None:
  # 0.01 x 0.2426 = 0.002426 -> 0.00: the engine requires every posted line amount > 0 on one side.
  assert generate_slp_lines(0.01) == []
