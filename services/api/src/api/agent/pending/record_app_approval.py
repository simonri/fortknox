"""The approval record for a person approving in the app, one by one or in bulk (port of
src/lib/pending-operations/record-app-approval.ts).

The same PendingOperationApproved processing-history row as the MCP, v1 and approval-rule doors append per attempt, with
channel 'app'. The actor is the person, recorded by id only, as the app's reject door records it. Best effort: the commit's
side effects already exist, so a failed append is logged and never undoes them.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending_operation_limits import SharedAcknowledgmentGroup
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session

log = structlog.get_logger("pending-operations/record-app-approval")


async def record_app_approval(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  operation: Mapping[str, Any],
  commit_method: Literal["user_accept", "bulk_accept"],
  outcome: str,
  shared_acknowledgment: SharedAcknowledgmentGroup | None = None,
) -> None:
  """`shared_acknowledgment`: a high-risk operation approved in bulk under one acknowledgment for its group, so
  behandlingshistorik tells it apart from a one-by-one confirmation."""
  try:
    await append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=company_id,
        correlation_id=operation["id"],
        aggregate_type="System",
        aggregate_id=operation["id"],
        event_type="PendingOperationApproved",
        payload={
          "operation_id": operation["id"],
          "operation_type": operation["operation_type"],
          "risk_level": operation["risk_level"],
          "outcome": outcome,
          "commit_method": commit_method,
          "channel": "app",
          **({"shared_acknowledgment": shared_acknowledgment} if shared_acknowledgment else {}),
        },
        actor={"type": "user", "id": str(user_id)},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.warning("failed to append PendingOperationApproved for an app approval", operationId=operation["id"], error=str(err))
