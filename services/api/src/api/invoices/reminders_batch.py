"""The daily reminder batch (src/lib/reminders/batch.ts, accounted#104): once a day, per company that turned reminders on, the
reminders due today are staged as ONE pending operation, reminder_daily_batch, for a person to review in Att göra. Shared by
the cron that stages it (reminders_gather), the commit (reminders_batch_commit) and the review route
(/pending-operations/{id}/items).

Nothing reaches a customer before an owner or administrator approved the batch in the web UI. Every item is decided again at
the send (reminders_dispatch): a batch approved in the afternoon sends nothing for an invoice paid at lunch."""

from collections.abc import Collection, Sequence
from typing import Literal, TypedDict

from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.zod import ZMoney, ZodModel, ZString
from api.invoices.reminders_policy import ReminderLevel

REMINDER_BATCH_TYPE = "reminder_daily_batch"

REMINDER_BATCH_ITEM_KIND = "reminder"
"""The item kind on collection_batch_removals, the table both daily batches take items out through."""

type ReminderBatchBankState = Literal["fresh", "stale", "no_bank"]
"""The bank check when the batch was gathered. fresh: the account the customer pays to synced within 24 hours and shows nothing
that could be this payment. stale or no_bank: nobody can tell, so the item goes out only because the approver saw this and
sent it anyway (never automatic)."""

# Overdue invoices on the ladder that get no reminder today and need a person, each with a sentence in the review
# (reminders.batch_excluded_*). Invoices that never join the ladder by themselves are not listed: a person reminds those from
# the invoice.
type ReminderBatchExcludedReason = Literal[
  # An unbooked incoming payment may be this invoice's: match it.
  "possible_payment",
  # The customer answered a reminder ("Jag har betalat" or "Något stämmer inte").
  "response",
  # A reminder bounced or was reported as spam.
  "undelivered",
  # Nobody knows whether a reminder went out: no answer from the provider, or a send interrupted before it was recorded. A send
  # the provider refused is tried again instead.
  "send_failed",
  # Reminded by the old sender: a person decides what comes next.
  "earlier_reminders",
  # The customer has no email address to remind.
  "no_email",
  # Fortknox cannot show the customer received the invoice.
  "not_delivered",
  # All three reminders went out and the invoice is still owed.
  "complete",
]

type ReminderBatchSkipReason = Literal["changed", "paid", "bank", "failed", "error"]
"""Why an approved item was not sent (reminders.batch_skip_*)."""


class ReminderBatchItemSchema(ZodModel):
  kind: Literal["reminder"]
  invoice_id: Uuid
  invoice_number: ZString | None
  customer_name: ZString | None
  # The customer's invoice address the reminder goes to (copies per the invoice settings come on top).
  recipient: ZString
  due_date: IsoDate
  level: ReminderLevel
  # What was left to pay when the batch was staged, in `currency`.
  remaining_amount: ZMoney
  currency: ZString
  bank: ReminderBatchBankState


class ReminderBatchExcludedSchema(ZodModel):
  invoice_id: Uuid
  invoice_number: ZString | None
  customer_name: ZString | None
  due_date: IsoDate
  reason: ReminderBatchExcludedReason


class ReminderBatchParamsSchema(ZodModel):
  # The day the batch was gathered (Europe/Stockholm).
  batch_date: IsoDate
  items: list[ReminderBatchItemSchema]
  excluded: list[ReminderBatchExcludedSchema]


class ReminderBatchSent(TypedDict):
  invoice_id: str
  level: ReminderLevel
  reminder_id: str


class ReminderBatchSkip(TypedDict):
  invoice_id: str
  reason: ReminderBatchSkipReason
  # The dispatch outcome behind it (a skip reason or a channel error code).
  code: str


class ReminderBatchCommitResult(TypedDict):
  batch_date: str
  sent: list[ReminderBatchSent]
  skipped: list[ReminderBatchSkip]
  sent_count: int
  skipped_count: int


def remaining_reminder_items(items: Sequence[ReminderBatchItemSchema], removed_invoice_ids: Collection[str]) -> list[ReminderBatchItemSchema]:
  """The staged items less the ones a person took out before approving (collection_batch_removals)."""
  return [item for item in items if item.invoice_id not in removed_invoice_ids]


def reminder_batch_title(batch_date: str, count: int, unconfirmed: int = 0) -> str:
  """Swedish, as every staged operation's title (the /pending list is in Swedish). A batch with nothing to send lists the
  reminders whose outcome nobody knows (unconfirmed)."""
  if count == 0 and unconfirmed > 0:
    return f"Påminnelser {batch_date}: {unconfirmed} {'påminnelse' if unconfirmed == 1 else 'påminnelser'} att kontrollera"
  return f"Påminnelser {batch_date}: {count} {'faktura' if count == 1 else 'fakturor'} att granska"
