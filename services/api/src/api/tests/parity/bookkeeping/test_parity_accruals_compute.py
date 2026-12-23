"""`api.bookkeeping.accruals_compute` against `src/lib/bookkeeping/accruals/compute.ts`, recorded from Node
(docs/port/tools/parity/record_bookkeeping_periods.py)."""

from types import SimpleNamespace
from typing import Any

from api.bookkeeping.accruals_compute import (
  accrued_cost_release_dates,
  compute_installment_amounts,
  compute_installments,
  count_calendar_months,
  day_after,
  deferral_release_date,
  first_of_month,
  invoice_month_only_accrual_rows,
  last_of_month,
  list_calendar_months,
  max_iso_date,
  replan_pending_installments,
)


def _null(value: Any) -> Any:
  """The recorded `undefined` as None (by its repr: pytest may load the parity conftest twice)."""
  return None if repr(value) == "UNDEFINED" else value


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


def test_last_of_month_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(last_of_month, parity_fixture("bookkeeping/accruals_last_of_month.expected.json.gz"))


def test_accrued_cost_release_dates_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(accrued_cost_release_dates, parity_fixture("bookkeeping/accruals_accrued_cost_release_dates.expected.json.gz"))


def test_deferral_release_date_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    deferral_release_date,
    parity_fixture("bookkeeping/accruals_deferral_release_date.expected.json.gz"),
    args=lambda a: [a[0], _null(a[1]) if len(a) > 1 else None],
  )


def test_invoice_month_only_accrual_rows_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    invoice_month_only_accrual_rows,
    parity_fixture("bookkeeping/accruals_invoice_month_only_rows.expected.json.gz"),
    args=lambda a: [a[0], [SimpleNamespace(**{k: _null(v) for k, v in item.items()}) for item in a[1]]],
  )


def test_replan_pending_installments_matches_ts(parity_fixture, assert_parity) -> None:
  def replan(params: dict[str, Any]) -> Any:
    return replan_pending_installments(
      total_amount=params["totalAmount"], period_start=params["periodStart"], period_end=params["periodEnd"], posted=params["posted"]
    )

  assert_parity(replan, parity_fixture("bookkeeping/accruals_replan_pending_installments.expected.json.gz"))
