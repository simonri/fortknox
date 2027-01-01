"""A proposal whose bank row got booked another way is closed, not left to fail (port of
src/lib/pending-operations/resolve-handled.ts).

A staged categorize_transaction, bulk_book_transactions or ignore_transaction waits for an approval. Meanwhile the person
books the same row by hand, and the proposal stays in the queue, approvable but dead: the commit refuses a booked row. This
reads the operations a list is about to show and closes those the database says can never commit
(is_transaction_booked, the one answer every booking door uses), as 'superseded': nobody judged the proposal, and nothing was booked by it.

Only a booked row counts. A possible duplicate is a person's call and is never closed here; a row that is missing, ignored or
unreadable leaves its proposal alone too. Runs where the queue is read, not where rows are booked: there are many booking
doors and one queue. Never raises: a list that cannot tidy itself still lists.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.access import UPDATABLE
from api.agent.pending.handled_elsewhere import HANDLED_ELSEWHERE_REASON
from api.agent.pending.transaction_claims import claimed_transaction_ids
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.invariants.uuid import is_uuid
from api.reconciliation import db

log = structlog.get_logger("pending-operations/resolve-handled")


def _rows_it_needs_unbooked(operation: Mapping[str, Any]) -> list[str]:
  """The bank rows an open proposal needs unbooked in order to commit."""
  if operation["operation_type"] == "ignore_transaction":
    id_ = (operation["params"] or {}).get("transaction_id")
    return [id_] if isinstance(id_, str) and id_ else []
  return claimed_transaction_ids(operation["operation_type"], operation["params"])


async def _close_handled(session: AsyncSession, company_id: UUID, operations: Sequence[Mapping[str, Any]]) -> list[str]:
  needs = {op["id"]: rows for op in operations if op["status"] == "pending" and (rows := _rows_it_needs_unbooked(op))}
  if not needs:
    return []
  wanted = sorted({row for rows in needs.values() for row in rows})
  if not all(is_uuid(row) for row in wanted):
    raise ValueError("a proposal names a bank row that is not a uuid")
  booked = {
    row["id"]
    for row in await db.rows(
      session,
      "SELECT id FROM transactions WHERE company_id = :c AND public.is_transaction_booked(id) AND id = ANY (CAST(:ids AS uuid[]))",
      {"c": company_id, "ids": wanted},
    )
  }
  handled = [id_ for id_, rows in needs.items() if any(row in booked for row in rows)]
  if not handled:
    return []
  closed = await db.rows(
    session,
    f"""
    UPDATE pending_operations
       SET status = 'rejected', resolved_at = now(), rejection_category = 'superseded', result_data = CAST(:result_data AS jsonb)
     WHERE id = ANY (CAST(:ids AS uuid[])) AND company_id = :c AND status = 'pending' AND {UPDATABLE}
    RETURNING id
    """,
    {"ids": handled, "c": company_id, "result_data": json.dumps({"auto_rejected": True, "reason": HANDLED_ELSEWHERE_REASON})},
  )
  return [row["id"] for row in closed]


async def resolve_handled_proposals(session: AsyncSession, company_id: UUID, operations: Sequence[Mapping[str, Any]]) -> list[str]:
  """Close the pending operations among `operations` whose bank row is already booked. Answers the ids actually closed
  (compare-and-set on 'pending': one approved or rejected meanwhile is left as it is)."""
  try:
    async with session.begin_nested():
      closed = await _close_handled(session, company_id, operations)
  except Exception as err:
    log.warning("handled proposals not closed", companyId=str(company_id), error=str(err))
    return []
  by_id = {op["id"]: op for op in operations}
  for id_ in closed:
    try:
      await append_processing_history_with_session(
        session,
        AppendEventInput(
          company_id=company_id,
          correlation_id=id_,
          aggregate_type="System",
          aggregate_id=id_,
          event_type="PendingOperationRejected",
          payload={
            "operation_id": id_,
            "operation_type": by_id[id_]["operation_type"],
            "risk_level": by_id[id_]["risk_level"],
            "channel": "system",
            "has_reason": False,
            "reason": HANDLED_ELSEWHERE_REASON,
          },
          actor={"type": "system", "id": "pending-operations/resolve-handled"},
          occurred_at=datetime.now(UTC),
        ),
      )
    except Exception as err:
      log.warning("Failed to append PendingOperationRejected audit event", operationId=id_, error=str(err))
  if closed:
    log.info("closed proposals whose bank row is already booked", companyId=str(company_id), count=len(closed))
  return closed
