"""Port of src/lib/pending-operations/__tests__/daily-batches.test.ts. DAILY_BATCH_TYPES_FILTER was PostgREST's spelling of the list."""

import pytest
from api.agent.daily_batches import DAILY_BATCH_TYPES, daily_batch_type_of, pending_daily_batch_type_of


def test_knows_the_collections_run_and_the_reminders_and_nothing_else() -> None:
  assert DAILY_BATCH_TYPES == ("collections_daily_batch", "reminder_daily_batch")
  assert daily_batch_type_of("collections_daily_batch") == "collections_daily_batch"
  assert daily_batch_type_of("reminder_daily_batch") == "reminder_daily_batch"
  assert daily_batch_type_of("send_invoice") is None


@pytest.mark.parametrize(
  ("operation_type", "status", "expected"),
  [
    ("reminder_daily_batch", "pending", "reminder_daily_batch"),
    ("reminder_daily_batch", "committed", None),
    ("create_invoice", "pending", None),
  ],
)
def test_opens_the_review_dialog_only_while_the_batch_waits_for_it(operation_type: str, status: str, expected: str | None) -> None:
  assert pending_daily_batch_type_of(operation_type, status) == expected
