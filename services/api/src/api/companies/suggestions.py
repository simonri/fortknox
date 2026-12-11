"""Staging a company suggestion (port of the `stage_company_suggestion` RPC, db_objects: tenancy, python_service;
ported early by tenancy.tests.02 for its pg test; agent's src/lib/suggestions/stage.ts is the caller).

One pending operation per company and suggestion key while it is open, staged as the system. A key that is open
(its operation still pending or committing), snoozed until a later time or declined for good is skipped. The answer
itself is the kept SQL trigger sync_company_suggestion_decision, which reads each decision off the operation.
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SYSTEM_ACTOR_LABEL = "Accounted"


async def stage_company_suggestion(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  suggestion_key: str,
  detector: str,
  rank: int | None,
  operation_type: str,
  title: str,
  params: dict[str, Any] | None,
  preview_data: dict[str, Any] | None,
  risk_level: str,
) -> dict[str, Any]:
  # Serialise stagers of one key: two events at once (two employees saved together) must not both find the key free.
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('company-suggestion:' || CAST(CAST(:c AS uuid) AS text) || ':' || CAST(:k AS text), 0))"),
    {"c": company_id, "k": suggestion_key},
  )

  row = (
    await session.execute(
      text("""
        SELECT s.id, s.state, s.pending_operation_id, s.snoozed_until > now() AS snoozing, to_jsonb(s.snoozed_until) #>> '{}' AS snoozed_until,
               (SELECT o.status FROM pending_operations o WHERE o.id = s.pending_operation_id) AS op_status
          FROM company_suggestions s
         WHERE s.company_id = :c AND s.suggestion_key = :k
         FOR UPDATE OF s
      """),
      {"c": company_id, "k": suggestion_key},
    )
  ).one_or_none()

  if row is not None:
    if row.state == "declined":
      return {"staged": False, "reason": "declined", "suggestion_id": str(row.id)}
    if row.state == "snoozed" and row.snoozing:
      return {"staged": False, "reason": "snoozed", "suggestion_id": str(row.id), "snoozed_until": row.snoozed_until}
    if row.state == "open" and row.pending_operation_id is not None and row.op_status in ("pending", "committing"):
      return {"staged": False, "reason": "open", "suggestion_id": str(row.id), "pending_operation_id": str(row.pending_operation_id)}

  op_id = (
    await session.execute(
      text("""
        INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, preview_data, actor_type, actor_label, risk_level)
        VALUES (:c, :u, :op, :title,
                coalesce(CAST(:params AS jsonb), '{}'::jsonb) || jsonb_build_object('suggestion_key', CAST(:k AS text)),
                coalesce(CAST(:preview AS jsonb), '{}'::jsonb),
                'system', :label, :risk)
        RETURNING id
      """),
      {
        "c": company_id,
        "u": user_id,
        "op": operation_type,
        "title": title,
        "params": None if params is None else json.dumps(params),
        "k": suggestion_key,
        "preview": None if preview_data is None else json.dumps(preview_data),
        "label": SYSTEM_ACTOR_LABEL,
        "risk": risk_level,
      },
    )
  ).scalar_one()

  suggestion_id = (
    await session.execute(
      text("""
        INSERT INTO company_suggestions (company_id, suggestion_key, detector, state, rank, pending_operation_id)
        VALUES (:c, :k, :d, 'open', coalesce(CAST(:r AS integer), 0), :op)
        ON CONFLICT (company_id, suggestion_key) DO UPDATE
           SET detector = EXCLUDED.detector,
               state = 'open',
               rank = EXCLUDED.rank,
               pending_operation_id = EXCLUDED.pending_operation_id,
               snoozed_until = NULL,
               decided_at = NULL
        RETURNING id
      """),
      {"c": company_id, "k": suggestion_key, "d": detector, "r": rank, "op": op_id},
    )
  ).scalar_one()

  return {"staged": True, "suggestion_id": str(suggestion_id), "pending_operation_id": str(op_id)}
