"""Whether one invoice gets a reminder today, and at which level (src/lib/reminders/policy.ts, accounted#104). Pure: the facts
come in, a decision comes out, nothing is read or sent.

- Owed is the printed amount less what the customer paid (the collections claim), from the due date in Europe/Stockholm,
  never from status alone. The bank check is not here: it reads the bank, so the sender runs it after this says remind
  (reminders_dispatch), and before every send.
- Only an invoice dated on or after the day the company turned reminders on, that reached the customer from Fortknox, joins
  the ladder by itself. Anything older or imported is reminded only when a person picks it, and once one of our reminders
  went out it follows the ladder.
- Level 1 first, one level per decision, and a level waits both for its day after the due date and for the gap the schedule
  gives it after the previous reminder, so a picked old invoice never gets level 2 the next morning.
- Anything a customer or a provider told us stops the ladder: an answer to a reminder, a bounce, a send whose outcome is
  unknown. A send the provider refused (nothing went out) does not: its level is due again, and the sender tries the same row
  once more.
- Automatic sending sends only for an invoice issued and delivered from Fortknox (sends_automatically): a picked imported or
  undelivered invoice follows the ladder, but each later level waits for a person.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, cast

from api.common.dates import add_days_iso, is_past_due, today_iso_stockholm
from api.invoices.collections_readiness import DeliveryEvidence
from api.invoices.matchable_statuses import is_owed_invoice_status

type ReminderLevel = Literal[1, 2, 3]
REMINDER_LEVELS: tuple[ReminderLevel, ...] = (1, 2, 3)

type ReminderSchedule = tuple[int, int, int]
"""Days after the due date for level 1, 2 and 3; strictly increasing, 1 to 365."""

DEFAULT_REMINDER_DAYS: ReminderSchedule = (15, 30, 45)
"""The company_settings defaults."""


def _is_day_count(value: Any) -> bool:
  return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 365


def reminder_schedule(settings: Mapping[str, Any]) -> ReminderSchedule:
  """The company's schedule, or the defaults when the stored days are not a strictly increasing 1 to 365 (the table refuses
  that too; rows written before the constraint, or a partial read, fall back rather than misfire)."""
  first, second, third = (settings.get(f"reminder_days_level_{level}") for level in REMINDER_LEVELS)
  if _is_day_count(first) and _is_day_count(second) and _is_day_count(third):
    days = cast(ReminderSchedule, (first, second, third))
    if days[0] < days[1] < days[2]:
      return days
  return DEFAULT_REMINDER_DAYS


@dataclass(frozen=True, slots=True)
class ReminderHistoryEntry:
  """One reminder already on record for the invoice (invoice_reminders)."""

  level: ReminderLevel
  status: Literal["reserved", "sent", "failed"]
  # Day it was sent in Europe/Stockholm (YYYY-MM-DD), None unless sent.
  sent_on: str | None
  # An InvoiceReminderProviderStatus value.
  provider_status: str | None
  response_type: Literal["marked_paid", "disputed"] | None
  # Written by the old sender (no mode): history, never a step of this ladder.
  legacy: bool
  # Failed rows: the reminder may have gone out (a provider without an answer, a send interrupted before it was recorded).
  # False: the provider refused it and nothing went out. None on a failed row reads as unknown.
  outcome_unknown: bool | None = None


@dataclass(frozen=True, slots=True)
class ReminderInvoiceFacts:
  """What the decision needs to know about the invoice and its customer."""

  # invoice for a customer invoice of our own; credit notes, quotes and the like are 'other'.
  kind: Literal["invoice", "other"]
  status: str
  invoice_date: str
  due_date: str
  # What the customer still owes of the printed amount (collection_claim().remaining).
  remaining: Decimal
  # A credit note against it that is not cancelled.
  credited: bool
  delivery: DeliveryEvidence
  # Came from another system (migration_source_records).
  imported: bool
  # Bankgirot debits it (autogiro payer number on the invoice).
  autogiro: bool
  # The customer's invoice email, or None when there is none to remind.
  recipient: str | None
  # customers.reminders_excluded: "Skicka aldrig påminnelser".
  customer_excluded: bool
  # The collections provider pursues it, or the company is connected (collections_reminder_guard).
  with_collections: bool


# Why an invoice gets no reminder today. Each is a sentence in the batch view (reminders.skip_*).
type ReminderSkipReason = Literal[
  "not_invoice",
  "credited",
  "not_sent",
  "paid",
  "not_overdue",
  "collections",
  "customer_excluded",
  "autogiro",
  "no_email",
  "response",
  "in_flight",
  "send_failed",
  "undelivered",
  "earlier_reminders",
  "imported",
  "not_delivered",
  "before_enabled",
  "not_due",
  "complete",
]


class ReminderDue(TypedDict):
  kind: Literal["remind"]
  level: ReminderLevel


class ReminderSkipped(TypedDict):
  kind: Literal["skip"]
  reason: ReminderSkipReason
  # For not_due: the day the next level falls due (YYYY-MM-DD).
  nextOn: NotRequired[str]


type ReminderDecision = ReminderDue | ReminderSkipped

# Provider outcomes that mean the reminder did not reach the customer.
_UNDELIVERED = frozenset({"bounced", "complained", "failed", "suppressed"})


def sends_automatically(invoice: ReminderInvoiceFacts) -> bool:
  """Whether automatic sending may send this invoice's reminder: issued in Fortknox (not imported) and delivered from it, the
  invoices that join the ladder by themselves. Any other invoice is reminded only with a person's approval, whatever level it
  is on."""
  return not invoice.imported and invoice.delivery == "delivered"


def _skip(reason: ReminderSkipReason) -> ReminderSkipped:
  return {"kind": "skip", "reason": reason}


def _invoice_stop(invoice: ReminderInvoiceFacts, today: str) -> ReminderSkipReason | None:
  # Owed, issued and overdue.
  if invoice.kind != "invoice":
    return "not_invoice"
  if invoice.credited:
    return "credited"
  if not is_owed_invoice_status(invoice.status):
    return "paid" if invoice.status == "paid" else "not_sent"
  if invoice.remaining <= 0:
    return "paid"
  if not is_past_due(invoice.due_date, today):
    return "not_overdue"
  # Someone else reminds, or nobody may.
  if invoice.with_collections:
    return "collections"
  if invoice.customer_excluded:
    return "customer_excluded"
  if invoice.autogiro:
    return "autogiro"
  return None if invoice.recipient else "no_email"


def _history_stop(history: Sequence[ReminderHistoryEntry]) -> ReminderSkipReason | None:
  """What the customer and the provider told us."""
  if any(h.response_type is not None for h in history):
    return "response"
  if any(h.status == "reserved" for h in history):
    return "in_flight"
  if any(h.status == "failed" and h.outcome_unknown is not False for h in history):
    return "send_failed"
  if any(h.provider_status in _UNDELIVERED for h in history):
    return "undelivered"
  # The old sender's reminders hold the levels they used (one row per invoice and level): a person decides what such an
  # invoice gets next.
  return "earlier_reminders" if any(h.status == "sent" and h.legacy for h in history) else None


def _joining_stop(invoice: ReminderInvoiceFacts, enabled_at: str | None) -> ReminderSkipReason | None:
  """Joining the ladder by itself: only when dated after the company turned reminders on and delivered from Fortknox."""
  if invoice.imported or invoice.delivery == "no_history":
    return "imported"
  if invoice.delivery == "not_delivered":
    return "not_delivered"
  enabled_on = today_iso_stockholm(datetime.fromisoformat(enabled_at)) if enabled_at else None
  return "before_enabled" if enabled_on is None or invoice.invoice_date < enabled_on else None


def decide_reminder(
  *,
  today: str,
  schedule: ReminderSchedule,
  enabled_at: str | None,
  invoice: ReminderInvoiceFacts,
  history: Sequence[ReminderHistoryEntry],
  picked: bool = False,
) -> ReminderDecision:
  """`today` in Europe/Stockholm; `enabled_at` is company_settings.reminders_enabled_at (ISO timestamp), None while reminders
  are off; `picked` when a person picked this invoice for a reminder now (the invoice page), not the daily run."""
  stop = _invoice_stop(invoice, today) or _history_stop(history)
  if stop:
    return _skip(stop)
  sent = [h for h in history if h.status == "sent"]
  if not sent and not picked and (stop := _joining_stop(invoice, enabled_at)):
    return _skip(stop)

  highest = max((h.level for h in sent), default=0)
  if highest >= len(REMINDER_LEVELS):
    return _skip("complete")
  level = REMINDER_LEVELS[highest]
  # A picked invoice gets level 1 now; every later level waits as usual.
  if picked and level == 1:
    return {"kind": "remind", "level": 1}

  next_on = add_days_iso(invoice.due_date, schedule[level - 1])
  last_sent_on = max((h.sent_on for h in sent if h.sent_on is not None), default=None)
  if level > 1 and last_sent_on:
    next_on = max(next_on, add_days_iso(last_sent_on, schedule[level - 1] - schedule[level - 2]))
  if today < next_on:
    return {"kind": "skip", "reason": "not_due", "nextOn": next_on}
  return {"kind": "remind", "level": level}
