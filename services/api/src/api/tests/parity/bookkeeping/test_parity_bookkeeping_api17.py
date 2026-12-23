"""bookkeeping.api.17 part 1 against Node (docs/port/tools/parity/record_bookkeeping_api17.py): storno-target.ts
correctionDateInFirstOpenPeriod, the day and year a rättelsepost for a locked verifikat lands on."""

from typing import Any

from api.bookkeeping.storno_target import correction_date_in_first_open_period


def test_correction_date_in_first_open_period_matches_ts(parity_fixture, assert_parity) -> None:
  def port(original_date: str, today: str, locked_through: str | None, fiscal_periods: list[dict[str, Any]]) -> dict[str, Any]:
    day, fiscal_period_id = correction_date_in_first_open_period(original_date, today, locked_through, fiscal_periods)
    return {"date": day, "fiscal_period_id": fiscal_period_id}

  assert_parity(port, parity_fixture("bookkeeping/api17_correction_date.expected.json.gz"))
