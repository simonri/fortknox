"""src/lib/bokslut/ixbrl/__tests__/thousand-kronor.test.ts."""

from decimal import Decimal

import pytest
from api.annual_report.ixbrl.whole_kronor import round_thousands


class TestRoundThousands:
  @pytest.mark.parametrize(
    ("kronor", "thousands"),
    [
      (0, 0),
      (1, 0),
      (499, 0),
      (500, 1),
      (501, 1),
      (1_499, 1),
      (1_500, 2),
      (2_650_400, 2_650),
      (2_650_500, 2_651),
      (999_499, 999),
      (999_500, 1_000),
      (123_456_789_500, 123_456_790),
    ],
  )
  def test_states_kronor_in_thousands(self, kronor: int, thousands: int) -> None:
    assert round_thousands(kronor) == thousands

  @pytest.mark.parametrize(("kronor", "thousands"), [(-499, 0), (-500, -1), (-1_499, -1), (-1_500, -2), (-4_684, -5), (-2_650_500, -2_651)])
  def test_rounds_a_half_away_from_zero_on_a_negative_figure(self, kronor: int, thousands: int) -> None:
    assert round_thousands(kronor) == thousands

  @pytest.mark.parametrize("kronor", [-499, Decimal("-0")])
  def test_never_answers_a_negative_zero(self, kronor: int | Decimal) -> None:
    assert str(round_thousands(kronor)) == "0"

  def test_rounds_the_whole_krona_figure_the_statements_print_not_the_ore_behind_it(self) -> None:
    # 499,50 kr prints as 500 kr in the statements, which is 1 tkr.
    assert [round_thousands(Decimal(kronor)) for kronor in ("499.5", "499.49", "-499.5")] == [1, 0, -1]

  def test_stays_within_500_kr_of_the_kronor_figure_so_both_can_be_tagged(self) -> None:
    for kronor in (0, 1, 499, 500, 501, 999, 1_000, 1_499, 1_500, 1_501, 73_500, 73_501, 9_999_500):
      for signed in (kronor, -kronor):
        assert abs(round_thousands(signed) * 1000 - signed) <= 500
