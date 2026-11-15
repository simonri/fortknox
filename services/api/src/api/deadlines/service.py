"""Deadline services. Stubs for the parts other modules need before tax (deadlines) is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub

# src/lib/deadlines/status-engine.ts ACTION_NEEDED_THRESHOLD_DAYS (stub value copied verbatim; pinned by
# tests/tenancy/test_owner_value_stubs.py): a deadline this many days away or closer needs action.
ACTION_NEEDED_THRESHOLD_DAYS = 14


def days_until_deadline(due_date: str) -> int:
  """Whole days from today (local midnight) to the due date's midnight, rounded up (Math.ceil); negative when past."""
  raise PortStub("src/lib/deadlines/status-engine.ts:daysUntilDeadline")
