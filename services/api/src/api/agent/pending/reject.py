"""Reject pending operations: the one write behind every "no" to a staged proposal (port of
src/lib/pending-operations/reject.ts): the dashboard's single and bulk reject, the MCP reject tool and the v1 REST endpoint.

Each door parses its own input and maps the per-id outcome to its own response. The write is here, so every door records the
same facts: status, category and reason when given, who rejected and through what (result_data, since pending_operations has
no resolved_by column), and one PendingOperationRejected audit row per rejected operation.

The UPDATE is a compare-and-set on status 'pending': commit claims rows atomically (pending -> committing), so a reject that
loses that race must not stamp 'rejected' over an operation that has since posted a verifikat.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.access import UPDATABLE
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.js_error import database_error_fields
from api.common.zod import js_trim
from api.reconciliation import db

log = structlog.get_logger("pending-operations/reject")


def _failed(stage: str, error: Any) -> dict[str, Any]:
  fields = database_error_fields(error) or {"message": str(error), "code": None}
  return {"ok": False, "stage": stage, "error": {"message": fields["message"], "code": fields["code"]}}


def _history_actor(actor: Mapping[str, Any]) -> dict[str, str]:
  """A key records its own kind: a service account's key as service_account (labelled with the account's name), any other key
  as api_key, the history's word for one; everything else is a person."""
  kind = actor["type"]
  recorded = kind if kind == "service_account" else "api_key" if kind in ("api_key", "mcp_oauth") else "user"
  return {"type": recorded, "id": str(actor.get("id") or actor["userId"]), **({"label": actor["label"]} if actor.get("label") else {})}


async def reject_pending_operations(session: AsyncSession, request: Mapping[str, Any]) -> dict[str, Any]:
  """`request` (the TS's input) is `{companyId, ids, category?, reason?, actor: {userId, type, id?, label?}, channel,
  withdrawn?}`: `category` is a person's verdict, or 'superseded' when the assistant withdraws a proposal; `withdrawn` says
  the stager took its own proposal back. Answers `{ok: True, outcomes: [{id, outcome, status?}]}` in the order of `ids`, the
  outcome one of 'rejected', 'not_found', 'not_pending' (with its `status`) and 'lost_race', or `{ok: False, stage: 'fetch' |
  'update', error: {message, code}}`. A malformed id fails the fetch with 22P02, so a door can answer it as not found."""
  company_id, actor = str(request["companyId"]), request["actor"]
  ids = [str(id_) for id_ in request["ids"]]
  withdrawn = request.get("withdrawn") is True
  reason = js_trim(request.get("reason") or "") or None

  found, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, status, operation_type, risk_level FROM pending_operations
       WHERE id = ANY (CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = CAST(:company_id AS uuid)
      """,
      {"ids": ids, "company_id": company_id},
    ),
  )
  if error is not None:
    return _failed("fetch", error)
  by_id = {row["id"]: row for row in found or []}
  pending = [id_ for id_ in ids if id_ in by_id and by_id[id_]["status"] == "pending"]

  rejected: set[str] = set()
  if pending:
    result_data = {
      "rejected_by": str(actor["userId"]),
      "rejected_via": actor["type"],
      **({"actor_id": str(actor["id"])} if actor.get("id") else {}),
      **({"reason": reason} if reason else {}),
      **({"withdrawn": True} if withdrawn else {}),
    }
    updated, error = await db.attempt(
      session,
      lambda: db.rows(
        session,
        f"""
        UPDATE pending_operations
           SET status = 'rejected', resolved_at = now(), result_data = CAST(:result_data AS jsonb),
               rejection_category = COALESCE(:category, rejection_category), rejection_reason = COALESCE(:reason, rejection_reason)
         WHERE id = ANY (CAST(CAST(:ids AS text[]) AS uuid[])) AND company_id = CAST(:company_id AS uuid) AND status = 'pending'
           AND {UPDATABLE}
        RETURNING id
        """,
        {"ids": pending, "company_id": company_id, "result_data": json.dumps(result_data), "category": request.get("category"), "reason": reason},
      ),
    )
    if error is not None:
      return _failed("update", error)
    rejected = {row["id"] for row in updated or []}

  # Best effort: the rejection stands even when the history write fails.
  for id_ in dict.fromkeys(id_ for id_ in ids if id_ in rejected):
    row = by_id[id_]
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
            "operation_type": row["operation_type"],
            "risk_level": row["risk_level"],
            "channel": request["channel"],
            "has_reason": reason is not None,
            **({"withdrawn": True} if withdrawn else {}),
          },
          actor=_history_actor(actor),
          occurred_at=datetime.now(UTC),
        ),
      )
    except Exception as err:
      log.warning("Failed to append PendingOperationRejected audit event", operationId=id_, error=str(err))

  def outcome(id_: str) -> dict[str, str]:
    row = by_id.get(id_)
    if row is None:
      return {"id": id_, "outcome": "not_found"}
    if id_ in rejected:
      return {"id": id_, "outcome": "rejected"}
    if row["status"] != "pending":
      return {"id": id_, "outcome": "not_pending", "status": row["status"]}
    # Read as pending, not updated: resolved by another session in between.
    return {"id": id_, "outcome": "lost_race"}

  return {"ok": True, "outcomes": [outcome(id_) for id_ in ids]}
