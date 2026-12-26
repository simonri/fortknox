"""The rules of a collection case's actions (port of src/lib/collections/stages.ts; how a stage
reads is the web's, apps/web/src/lib/collections/stages.ts).
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from api.common.observability.redact import iso_string

START_CASE_ACTIONS = frozenset({"start", "approve_step"})
"""Actions that begin new work (the contract's start actions): they pass the start gates and re-run the bank check. Every other
action serves the open case and runs whatever the start gates say."""

WEB_ONLY_CASE_ACTIONS = frozenset({"start", "approve_step", "confirm_not_paid", "contest_dispute", "approve_legal_action"})
"""Actions an agent may stage but only a person may approve in the web UI: each one escalates against the customer or overrides
what the customer said (requires_web_approval reads this list)."""

MIN_ACTION_MESSAGE = 10
"""The shortest written reason an action that needs one accepts."""

MAX_PAUSE_DAYS = 14
"""The latest a pause may run to: the provider postpones a planned step by at most 14 days (its answer of 2026-10-16); a longer
hold is a pause without a date."""

MESSAGE_REQUIRED_ACTIONS = frozenset({"dispute", "confirm_not_paid"})

BANK_CHECKED_ACTIONS = frozenset({"start", "approve_step", "confirm_not_paid"})
"""Actions after which the provider may keep pursuing the customer: the bank is checked first."""

LEDGER_ONLY_CASE_ACTIONS = frozenset({"already_paid"})
"""Actions the ledger never sends. When the customer has paid, the payment is booked on the invoice and reported to the provider,
which closes the case; when not, confirm_not_paid contests the customer's word. Telling the provider "paid" without a payment
would leave the books and the provider's case apart."""


def pause_until_window(today: str) -> tuple[str, str]:
  """The dates a pause may run to, inclusive: from tomorrow to MAX_PAUSE_DAYS ahead of `today` (the Stockholm date)."""
  day = date.fromisoformat(today)
  return (day + timedelta(days=1)).isoformat(), (day + timedelta(days=MAX_PAUSE_DAYS)).isoformat()


def withdraw_fee_info(opened_at: str, free_days: int | None, now: datetime) -> dict[str, Any]:
  """withdrawFeeInfo: a withdrawal within the provider's free days after the handover costs nothing; after them, or when the
  provider states none, the withdraw dialog shows the fee line and the person confirms it."""
  try:
    opened = datetime.fromisoformat(opened_at)
  except ValueError:
    opened = None
  if free_days is None or opened is None:
    return {"mayApply": True, "freeDays": free_days, "freeUntil": None}
  if opened.tzinfo is None:
    opened = opened.replace(tzinfo=UTC)
  until = opened + timedelta(days=free_days)
  return {"mayApply": now > until, "freeDays": free_days, "freeUntil": iso_string(until)}
