"""A salary run whose payment date has not come yet (port of src/lib/salary/payout-date.ts, ported early by
salary.delta.02).

Booking such a run dates its vouchers, the bank leg included, on a payout that has not happened (crm#1216). Every door
that records or posts a payout (the paid and book routes, the v1 verbs, the MCP tools) refuses it without the caller's
explicit confirm_payment_date_ahead. Confirmed, it goes through: some companies pay early on purpose.
"""

from collections.abc import Mapping
from typing import Any

from api.common.dates import today_iso_stockholm
from api.money import js_math_round, to_double

PAYMENT_DATE_AHEAD_UNCONFIRMED = "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED"


def is_payment_date_ahead(payment_date: str | None, today: str | None = None) -> bool:
  """The date falls after today's Swedish calendar day."""
  return isinstance(payment_date, str) and payment_date != "" and payment_date > (today or today_iso_stockholm())


def needs_future_payout_confirm(payment_date: str | None, no_payout: bool, today: str | None = None) -> bool:
  """A run with no payout has nothing to have paid, so it is never asked about."""
  return not no_payout and is_payment_date_ahead(payment_date, today)


def payment_date_ahead_refusal(run: Mapping[str, Any], confirmed: bool | None, today: str | None = None) -> dict[str, Any] | None:
  if confirmed is True:
    return None
  today = today or today_iso_stockholm()
  total_net = run.get("total_net")
  no_payout = js_math_round(to_double(total_net if total_net is not None else 0) * 100) == 0
  if not needs_future_payout_confirm(run.get("payment_date"), no_payout, today):
    return None
  return {"ok": False, "code": PAYMENT_DATE_AHEAD_UNCONFIRMED, "details": {"payment_date": run["payment_date"], "today": today}}
