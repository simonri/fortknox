"""What has to hold before a verifikat with an upplupen line is posted (port of
lib/bookkeeping/accruals/accrued-cost-guard.ts, ported early by bookkeeping.delta.21).

A 29xx supplier line is the cost of months before the invoice month; each month's share books on that month's last day
right after the registration commits. The customer mirror (#62) is the upplupen intäkt on 17xx. Two things would break
that, and both are refused before anything is written:

  - a period that reaches the invoice month: that month's own share is not accrued, so the line has to be split;
  - a month-end that cannot take an entry (closed or locked period, on or before the company lock date, no fiscal
    year). The share belongs to that month, so it is never moved to another one.

Both also refuse the opposite mistake (accounted#113): a deferral (a cost on 17xx, revenue on 29xx) of a period that
ends before the invoice month. The DB triggers stay authoritative.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import (
  AccrualDirection,
  is_accrued_cost_account,
  is_accrued_income_account,
  item_has_accrual,
  past_period_deferral_suggestion,
  period_ends_before_invoice_month,
)
from api.bookkeeping.accruals_compute import accrued_cost_release_dates
from api.bookkeeping.service import (
  AccruedCostBlockedDate,
  AccruedCostPeriodInvalidError,
  AccruedCostPeriodLockedError,
  AccruedIncomePeriodInvalidError,
  AccruedIncomePeriodLockedError,
  DeferralPeriodPastError,
)
from api.public_v1 import service as public_v1


def _assert_no_past_period_deferral(direction: AccrualDirection, invoice_date: str, items: Sequence[Mapping[str, Any]]) -> None:
  """assertNoPastPeriodDeferral: DeferralPeriodPastError for the first line that defers a period ending before the
  invoice month. Pure."""
  for item in items:
    if not item_has_accrual(item):
      continue
    balance_account = item.get("accrual_balance_account")
    suggested = past_period_deferral_suggestion(direction, item.get("account_number"), balance_account, _day(item["accrual_period_end"]), invoice_date)
    if suggested:
      raise DeferralPeriodPastError(direction, _day(item["accrual_period_start"]), _day(item["accrual_period_end"]), invoice_date, balance_account, suggested)


def _day(value: Any) -> str:
  """A date column as the ISO string PostgREST carried."""
  return str(value)


async def _blocked_month_ends(session: AsyncSession, company_id: UUID | str, lines: Sequence[Mapping[str, Any]]) -> list[AccruedCostBlockedDate]:
  """The month-ends of `lines` that cannot take an entry, with the reason."""
  dates = sorted({date for item in lines for date in accrued_cost_release_dates(_day(item["accrual_period_start"]), _day(item["accrual_period_end"]))})
  blocked: list[AccruedCostBlockedDate] = []
  for date in dates:
    verdict = await public_v1.check_period_lock(session, company_id, date)
    # check_period_lock answers "open" for a date no fiscal year covers; the release posting service never creates one,
    # so a missing year blocks an upplupen post too.
    if not verdict["locked"] and verdict.get("reason") != "no_fiscal_period":
      continue
    blocked.append({"date": date, "reason": verdict.get("reason") or "lookup_failed"})
  return blocked


async def _assert_accrued(
  session: AsyncSession,
  company_id: UUID | str,
  invoice_date: str,
  items: Sequence[Mapping[str, Any]],
  is_accrued: Callable[[str | None], bool],
  invalid: type[AccruedCostPeriodInvalidError] | type[AccruedIncomePeriodInvalidError],
  locked: type[AccruedCostPeriodLockedError] | type[AccruedIncomePeriodLockedError],
) -> None:
  accrued = [item for item in items if item_has_accrual(item) and is_accrued(item.get("accrual_balance_account"))]
  if not accrued:
    return
  for item in accrued:
    start, end = _day(item["accrual_period_start"]), _day(item["accrual_period_end"])
    if not period_ends_before_invoice_month(end, invoice_date):
      raise invalid(start, end, invoice_date)
  blocked = await _blocked_month_ends(session, company_id, accrued)
  if blocked:
    raise locked(blocked)


async def assert_accrued_cost_lines_bookable(session: AsyncSession, company_id: UUID | str, invoice_date: str, items: Sequence[Mapping[str, Any]]) -> None:
  """assertAccruedCostLinesBookable: refuse a 29xx supplier line that cannot be booked as an upplupen kostnad, and a
  17xx line whose period ends before the invoice month. No reads when no line is a 29xx one."""
  _assert_no_past_period_deferral("expense", invoice_date, items)
  await _assert_accrued(session, company_id, invoice_date, items, is_accrued_cost_account, AccruedCostPeriodInvalidError, AccruedCostPeriodLockedError)


async def assert_accrued_income_lines_bookable(session: AsyncSession, company_id: UUID | str, invoice_date: str, items: Sequence[Mapping[str, Any]]) -> None:
  """assertAccruedIncomeLinesBookable: refuse a 17xx invoice line that cannot be booked as an upplupen intäkt, and a
  29xx line whose period ends before the invoice month. No reads when no line is a 17xx one."""
  _assert_no_past_period_deferral("revenue", invoice_date, items)
  await _assert_accrued(session, company_id, invoice_date, items, is_accrued_income_account, AccruedIncomePeriodInvalidError, AccruedIncomePeriodLockedError)
