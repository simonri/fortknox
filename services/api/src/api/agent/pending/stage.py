"""Insert one staged pending operation for a door outside the MCP server (port of src/lib/pending-operations/stage.ts): the v1 stage mode
(`?stage=true` on an operation write, api.operations.v1).

The row is what the MCP staging path writes for the same operation, so every approval door treats it the same: the risk tier from the one
table, no plaintext personnummer, the advisory note folded into the preview the approver sees, the staging credential as the actor and the
stager's reason. Not here: the MCP-only parts (the agent session's skill provenance, the cross-company batch id, the per-tool
idempotency_key). The v1 door's Idempotency-Key is the wrapper's.
"""

from collections.abc import Mapping
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.agent_reason import agent_reason_column, write_with_agent_reason
from api.agent.pending.staged_advisories import staged_advisories
from api.agent.pending.staging_pii_guard import assert_no_plaintext_personnummer
from api.agent.risk_tiers import RiskLevel, get_risk_level
from api.bookkeeping.period_status import resolve_period_status_for_date
from api.common.js_error import database_error_fields
from api.common.js_json import js_stringify, to_js_value
from api.common.observability.trace_column import trace_id_column, write_with_trace_id
from api.reconciliation import db

_log = structlog.get_logger("pending-operations/stage")

_JSON_COLUMNS = ("params", "preview_data")


def staged_risk_level(operation_type: str, params: Mapping[str, Any]) -> RiskLevel:
  """stagedRiskLevel: the tier the row is staged with. Params under `changes` (update_recurring_schedule) are flattened for the check, so a
  param that escalates the tier (auto_send) is seen."""
  changes = params.get("changes")
  return get_risk_level(operation_type, {**params, **changes} if isinstance(changes, Mapping) else params)


async def _insert(session: AsyncSession, columns: Mapping[str, Any]) -> dict[str, Any]:
  values = ", ".join(f"CAST(:{name} AS jsonb)" if name in _JSON_COLUMNS else f":{name}" for name in columns)
  sql = f"INSERT INTO pending_operations ({', '.join(columns)}) VALUES ({values}) RETURNING *"
  row, error = await db.attempt(session, lambda: db.one(session, sql, columns))
  return {"data": row, "error": None if error is None else database_error_fields(error) or {"message": str(error), "code": None}}


async def insert_staged_operation(session: AsyncSession, input_: Mapping[str, Any], log: Any = None) -> dict[str, Any]:
  """insertStagedOperation: `{row, periodStatus?}`. `input_` is {company_id, user_id, operation_type, title, params, preview_data,
  actor: {type, id?, label?}, date_for_period_check?, compliance_note?, agent_reason?}, its reason already normalized."""
  log = log or _log
  company_id, operation_type, actor = input_["company_id"], input_["operation_type"], input_["actor"]
  params, preview_data = to_js_value(input_["params"]), to_js_value(input_["preview_data"])
  assert_no_plaintext_personnummer(params, "params")
  assert_no_plaintext_personnummer(preview_data, "preview_data")

  # An approval that would change a momsdeklaration already filed says so on the proposal, as the MCP staging path does.
  advised = await staged_advisories(
    session,
    company_id,
    {"operation_type": operation_type, "params": params, "preview_data": preview_data},
    input_.get("compliance_note"),
    user_id=input_["user_id"],
    log=log,
  )

  # A hint for the client, never a gate: the dry run already ran the commit's checks, and the triggers stay the authority.
  period_status = None
  if input_.get("date_for_period_check"):
    try:
      period_status = await resolve_period_status_for_date(session, company_id, input_["date_for_period_check"])
    except Exception as err:
      log.warning("period status lookup failed while staging", operationType=operation_type, error=str(err))

  async def write(trace_id: str | None) -> dict[str, Any]:
    async def with_reason(agent_reason: str | None) -> dict[str, Any]:
      return await _insert(
        session,
        {
          "company_id": company_id,
          "user_id": input_["user_id"],
          "operation_type": operation_type,
          "title": input_["title"],
          "params": js_stringify(params),
          "preview_data": js_stringify(to_js_value(advised.preview)),
          "actor_type": actor["type"],
          "actor_id": actor.get("id"),
          "actor_label": actor.get("label"),
          "risk_level": staged_risk_level(operation_type, params),
          **trace_id_column(trace_id),
          **agent_reason_column(agent_reason),
        },
      )

    return await write_with_agent_reason(input_.get("agent_reason"), with_reason)

  written = await write_with_trace_id(write)
  if written["error"] is not None or written["data"] is None:
    raise RuntimeError(f"Failed to stage operation: {written['error']['message'] if written['error'] else 'no row returned'}")
  return {"row": written["data"], **({"periodStatus": period_status} if period_status is not None else {})}
