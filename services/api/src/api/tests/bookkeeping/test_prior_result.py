"""Port of src/lib/core/bookkeeping/__tests__/prior-result-guard.test.ts (pure, line for line)."""

from typing import Any

from api.bookkeeping.prior_result import (
  CarryEntry,
  moved_off_carry,
  over_disposed_amount,
  over_moved_carry,
  remaining_carry,
  result_account_leftover,
  result_account_residual,
)


def row(account_number: str, closing_debit: float, closing_credit: float) -> dict[str, Any]:
  return {"account_number": account_number, "closing_debit": closing_debit, "closing_credit": closing_credit}


def entry(source_type: str, voucher: str, lines: list[tuple[str, float, float]]) -> CarryEntry:
  return CarryEntry(source_type, voucher, [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines])


class TestResultAccountLeftover:
  def test_reports_a_prior_profit_still_on_2099_before_the_close(self) -> None:
    assert result_account_leftover([row("1930", 50000, 0), row("2099", 0, 20000)], "2099") == 20000

  def test_reports_a_prior_loss_as_a_negative_leftover(self) -> None:
    assert result_account_leftover([row("2099", 4000, 0)], "2099") == -4000

  def test_is_0_when_the_result_account_is_empty_or_absent(self) -> None:
    assert result_account_leftover([row("2099", 20000, 20000)], "2099") == 0
    assert result_account_leftover([row("1930", 100, 0)], "2099") == 0

  def test_ignores_ore_level_noise(self) -> None:
    assert result_account_leftover([row("2069", 0, 0.004)], "2069") == 0


class TestRemainingCarry:
  def test_carries_the_whole_ib_when_nothing_was_booked_by_hand(self) -> None:
    assert remaining_carry(30000, 0) == 30000
    assert remaining_carry(-4000, 0) == -4000

  def test_carries_nothing_when_a_hand_booking_moved_it_all(self) -> None:
    assert remaining_carry(30000, -30000) == 0
    assert remaining_carry(-4000, 4000) == 0

  def test_carries_only_the_rest_after_a_partial_hand_booking(self) -> None:
    assert remaining_carry(30000, -10000) == 20000
    assert remaining_carry(-4000, 1500) == -2500

  def test_carries_nothing_when_the_hand_booking_moved_more_than_was_carried_in(self) -> None:
    assert remaining_carry(30000, -45000) == 0

  def test_never_carries_more_than_the_ib_when_a_booking_went_the_same_direction(self) -> None:
    assert remaining_carry(30000, 5000) == 30000

  def test_carries_nothing_when_there_is_no_ib(self) -> None:
    assert remaining_carry(0, -5000) == 0


class TestMovedOffCarry:
  def test_counts_the_automatic_omforing(self) -> None:
    moved = moved_off_carry([entry("result_appropriation", "A2", [("2099", 20000, 0), ("2098", 0, 20000)])], "2099", ["2098", "2091"], 20000)
    assert moved == {"net": -20000, "vouchers": ["A2"]}

  def test_counts_only_the_lines_against_the_carry_in_a_hand_booked_disposition(self) -> None:
    moved = moved_off_carry(
      [entry("manual", "A12", [("2067", 0, 30000), ("2069", 30000, 0), ("2069", 0, 12000), ("2099", 12000, 0)])], "2069", ["2068", "2067"], 30000
    )
    assert moved == {"net": -30000, "vouchers": ["A12"]}

  def test_ignores_a_storno_the_opening_balance_and_the_closing_entry(self) -> None:
    moved = moved_off_carry(
      [
        entry("storno", "A16", [("2069", 0, 30000), ("2068", 30000, 0)]),
        entry("opening_balance", "A10", [("2069", 0, 30000)]),
        entry("year_end", "A14", [("2069", 0, 12000)]),
      ],
      "2069",
      ["2068", "2067"],
      30000,
    )
    assert moved == {"net": 0, "vouchers": []}

  def test_does_not_count_a_2099_booking_that_moves_nothing_to_a_disposition_account(self) -> None:
    moved = moved_off_carry([entry("manual", "A11", [("2099", 20000, 0), ("8999", 0, 20000)])], "2099", ["2098", "2091"], 20000)
    assert moved == {"net": 0, "vouchers": []}

  def test_counts_credits_against_a_carried_loss(self) -> None:
    moved = moved_off_carry([entry("manual", "A5", [("2099", 0, 4000), ("2091", 4000, 0)])], "2099", ["2098", "2091"], -4000)
    assert moved == {"net": 4000, "vouchers": ["A5"]}


FY2022 = [
  entry("result_appropriation", "A181", [("2099", 151986.05, 0), ("2098", 0, 151986.05)]),
  entry("import", "A176", [("2091", 0, 151178.05), ("2099", 151178.05, 0)]),
  entry("import", "A177", [("2099", 0, 2056.87)]),
  entry("import", "A178", [("2091", 0, 2), ("2099", 2, 0), ("2099", 94, 0)]),
]
TB_2022 = [row("2099", 149217.18, 0), row("8999", 2056.87, 94)]


class TestOverMovedCarry:
  def test_is_0_while_the_dispositions_moved_at_most_what_was_carried_in(self) -> None:
    assert over_moved_carry(30000, -30000) == 0
    assert over_moved_carry(30000, -10000) == 0
    assert over_moved_carry(30000, 5000) == 0
    assert over_moved_carry(0, -5000) == 0

  def test_reports_what_was_moved_beyond_the_carry_with_the_opposite_sign(self) -> None:
    assert over_moved_carry(151986.05, -303260.1) == -151274.05
    assert over_moved_carry(-4000, 9000) == 5000


class TestResultAccountResidual:
  def test_leaves_out_this_years_result_closed_onto_the_account_through_8999(self) -> None:
    assert result_account_residual(TB_2022, "2099") == -151180.05

  def test_is_0_when_the_account_holds_exactly_this_years_hand_closed_result(self) -> None:
    assert result_account_residual([row("2069", 12000, 0), row("8999", 0, 12000)], "2069") == 0
    assert result_account_residual([row("2099", 0, 1962.87), row("8999", 1962.87, 0)], "2099") == 0

  def test_is_the_plain_balance_when_nothing_was_closed_by_hand(self) -> None:
    assert result_account_residual([row("2099", 0, 20000), row("1930", 20000, 0)], "2099") == 20000
    assert result_account_residual([row("1930", 100, 0)], "2099") == 0


class TestOverDisposedAmount:
  def test_is_the_smaller_of_the_over_moved_carry_and_the_residual(self) -> None:
    assert over_disposed_amount(-151274.05, -151180.05) == -151180.05
    assert over_disposed_amount(-5000, -8000) == -5000
    assert over_disposed_amount(4000, 2500) == 2500

  def test_is_0_once_a_correction_entry_cleared_the_residual(self) -> None:
    assert over_disposed_amount(-151274.05, 0) == 0

  def test_is_0_when_nothing_was_over_moved_or_the_residual_has_the_carrys_sign(self) -> None:
    assert over_disposed_amount(0, -5000) == 0
    assert over_disposed_amount(-12000, 5000) == 0


class TestOverDisposedPriorResult:
  def test_measures_the_migrated_aktiebolag_end_to_end(self) -> None:
    moved = moved_off_carry(FY2022, "2099", ["2098", "2091"], 151986.05)
    assert moved["vouchers"] == ["A181", "A176", "A178"]
    assert remaining_carry(151986.05, moved["net"]) == 0
    excess = over_disposed_amount(over_moved_carry(151986.05, moved["net"]), result_account_residual(TB_2022, "2099"))
    assert excess == -151180.05
    assert result_account_leftover(TB_2022, "2099") == -149217.18

  def test_clears_once_a_correction_entry_moves_the_excess_back(self) -> None:
    moved = moved_off_carry([*FY2022, entry("manual", "A190", [("2091", 151180.05, 0), ("2099", 0, 151180.05)])], "2099", ["2098", "2091"], 151986.05)
    corrected = [row("2099", 149217.18, 151180.05), row("8999", 2056.87, 94)]
    assert over_moved_carry(151986.05, moved["net"]) == -151274.05
    assert over_disposed_amount(over_moved_carry(151986.05, moved["net"]), result_account_residual(corrected, "2099")) == 0

  def test_does_not_flag_this_years_loss_re_homed_in_the_disposition_verifikat(self) -> None:
    moved = moved_off_carry([entry("manual", "A12", [("2067", 0, 30000), ("2069", 30000, 0), ("2069", 12000, 0)])], "2069", ["2068", "2067"], 30000)
    assert over_moved_carry(30000, moved["net"]) == -12000
    tb = [row("2069", 12000, 0), row("8999", 0, 12000)]
    assert over_disposed_amount(over_moved_carry(30000, moved["net"]), result_account_residual(tb, "2069")) == 0
