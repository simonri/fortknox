"""`api.bookkeeping.accruals_compute` against `src/lib/bookkeeping/accruals/compute.ts`, recorded from Node
(docs/port/tools/parity/record_bookkeeping_periods.py)."""

from api.bookkeeping.accruals_compute import (
  compute_installment_amounts,
  compute_installments,
  count_calendar_months,
  day_after,
  first_of_month,
  list_calendar_months,
  max_iso_date,
)


def test_compute_installment_amounts_matches_ts(parity_fixture, assert_parity) -> None:
  # The öre split runs Math.round(total * 100) on the double, so the money edges (ties, drift) are the point.
  assert_parity(compute_installment_amounts, parity_fixture("bookkeeping/accruals_compute_installment_amounts.expected.json.gz"))


def test_compute_installments_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(compute_installments, parity_fixture("bookkeeping/accruals_compute_installments.expected.json.gz"))


def test_first_of_month_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(first_of_month, parity_fixture("bookkeeping/accruals_first_of_month.expected.json.gz"))


def test_day_after_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(day_after, parity_fixture("bookkeeping/accruals_day_after.expected.json.gz"))


def test_list_calendar_months_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(list_calendar_months, parity_fixture("bookkeeping/accruals_list_calendar_months.expected.json.gz"))


def test_count_calendar_months_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(count_calendar_months, parity_fixture("bookkeeping/accruals_count_calendar_months.expected.json.gz"))


def test_max_iso_date_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(max_iso_date, parity_fixture("bookkeeping/accruals_max_iso_date.expected.json.gz"))
