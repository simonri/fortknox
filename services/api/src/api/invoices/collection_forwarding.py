"""The payment-forward outbox drain of collections: the claim_collection_forwards, finish_collection_forward and
seed_collection_forwards RPCs (migration 20261012030400_collection_payment_forwards.sql; db_objects: platform,
python_service; called by src/lib/collections/forwarding.ts).

Stubs (PLAN 4.10), needed by platform.tests.06 (tests/integrity/test_pg_collection_payment_forwards.py);
invoicing.api.18 ports them with forwarding.ts.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub

ForwardResult = Literal["reported", "reverted", "retry", "failed", "skipped"]
FinishStatus = Literal["lease_lost", "forwarded", "revert_pending", "reverted", "pending", "failed", "skipped"]


class ClaimedForward(TypedDict):
  id: UUID
  company_id: UUID
  case_id: UUID
  kind: str
  invoice_payment_id: UUID | None
  credit_invoice_id: UUID | None
  amount: Decimal
  payment_date: date
  status: str
  attempts: int
  request_amount: Decimal | None
  sent_amount: Decimal | None
  lease_token: UUID


async def claim_collection_forwards(session: Any, limit: int, lease_seconds: int, company_id: UUID | None = None) -> list[ClaimedForward]:
  """Lease up to `limit` forwards for `lease_seconds`: per case only its head (a revert_pending row first, then the
  oldest pending), only when the head is due (next_attempt_at passed, no live lease) and the case is registered with a
  provider reference; rows another caller holds are skipped (FOR UPDATE SKIP LOCKED). Each claimed row gets a new
  lease_token and attempts + 1. Refuses `p_limit must be between 1 and 500` and `p_lease_seconds must be between 10
  and 3600` (invalid_parameter_value)."""
  raise PortStub("supabase/migrations/20261012030400_collection_payment_forwards.sql:claim_collection_forwards")


async def finish_collection_forward(
  session: Any,
  forward_id: UUID,
  lease_token: UUID,
  result: ForwardResult,
  provider_ref: str | None = None,
  sent_amount: Decimal | None = None,
  ignored_amount: Decimal | None = None,
  error: str | None = None,
  retry_at: datetime | None = None,
) -> FinishStatus:
  """Finish a claimed forward with what the provider answered and return its new status: 'lease_lost' when the row
  is gone or the token is not its lease; a report of a payment removed in flight becomes revert_pending
  (last_error payment_removed_in_flight); retry keeps the status and rests the row until `retry_at`; a retry or
  failure of a skipped row stays skipped. Clears the lease and records provider_ref, sent and ignored amounts
  (rounded to öre) and forwarded_at/reverted_at as the SQL did. Refuses an unknown result."""
  raise PortStub("supabase/migrations/20261012030400_collection_payment_forwards.sql:finish_collection_forward")


async def seed_collection_forwards(session: Any, case_id: UUID, payments: list[dict[str, Any]], credit_notes: list[dict[str, Any]]) -> int:
  """Record what the handover request already told the provider ({paymentRef, date, amount} and {creditRef, date,
  amount} items) as forwarded, a payment ref whose row is gone as revert_pending, and turn a pending row of a seeded
  payment or credit note into forwarded (never a second report). Refs that are not uuids, amounts that are not
  positive, payment rows of another invoice or company and credit notes not crediting the case's invoice are
  skipped. Returns the number of items written. Refuses COLLECTION_CASE_NOT_FOUND."""
  raise PortStub("supabase/migrations/20261012030400_collection_payment_forwards.sql:seed_collection_forwards")


def schedule_collection_forward_drain(session: Any, company_id: UUID | str | None) -> None:
  """src/lib/collections/forward-hook.ts scheduleCollectionForwardDrain: report the company's waiting payment and
  credit-note forwards to the collections provider once this request has answered. Behaving stub: nothing is scheduled,
  the sync cron drains the outbox (invoicing.api.18)."""


async def act_on_forward_issue(
  session: Any, *, company_id: Any, invoice_id: str, forward_id: str, action: Literal["retry", "resolve"], user_id: Any
) -> dict[str, Any]:
  """src/lib/collections/forwarding.ts actOnForwardIssue: send a failed report or revert again, or mark it handled;
  `{ok: True}`, or `{ok: False, code}` with code COLLECTION_FORWARD_NOT_FOUND or COLLECTION_FORWARD_NOT_ACTIONABLE."""
  raise PortStub("src/lib/collections/forwarding.ts:actOnForwardIssue")
