"""The daily batches a cron stages once a day per company (port of src/lib/pending-operations/daily-batches.ts): the collections run and
the reminders. A person reviews each in its own dialog, never through the generic approval card, and Att göra counts each on a row of its
own instead of as an agent proposal."""

from typing import Final

from api.invoices.collections_batch import COLLECTIONS_BATCH_TYPE
from api.invoices.reminders_batch import REMINDER_BATCH_TYPE

DAILY_BATCH_TYPES: Final = (COLLECTIONS_BATCH_TYPE, REMINDER_BATCH_TYPE)


def daily_batch_type_of(operation_type: str) -> str | None:
  """The operation's daily batch type, None for every other operation."""
  return operation_type if operation_type in DAILY_BATCH_TYPES else None


def pending_daily_batch_type_of(operation_type: str, status: str) -> str | None:
  """The daily batch type of an operation still waiting for its review, or None."""
  return daily_batch_type_of(operation_type) if status == "pending" else None
