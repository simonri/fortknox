"""What the decisions a person takes on a company's behalf share: the row that is decided is written by one statement, and the audit_log row
behandlingshistorik reads is written beside it (from the RPCs set_company_package_choice, create_company_grant and revoke_company_grant)."""

import json
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# audit_log's actor types. A type outside the list is recorded as the user, never a reason to fail the decision.
_ACTOR_TYPES: Final = frozenset(("user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"))


def recorded_actor(actor_type: str | None, actor_label: str | None) -> dict[str, str | None]:
  """The credential that relayed the approval, as audit_log and the decided row record it."""
  return {"actor_type": actor_type if actor_type in _ACTOR_TYPES else "user", "actor_label": (actor_label or "")[:200] or None}


async def lock_decision(session: AsyncSession, key: str) -> None:
  """One decision of this kind at a time: what is read and what is written see the same state."""
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(CAST(:key AS text), 0))"), {"key": key})


async def record_decision(
  session: AsyncSession,
  company_id: UUID | str,
  decided_by: UUID | str,
  table: str,
  *,
  old: dict[str, Any] | None,
  new: dict[str, Any],
  description: str,
  actor: dict[str, str | None],
  record_id: UUID | str | None = None,
) -> None:
  """The audit_log row of a decision; `old` and `new` are the decided row's to_jsonb states. `record_id` names a row that has no id of its own."""
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
      VALUES (CAST(:user AS uuid), CAST(:company AS uuid), :action, :table, CAST(:record AS uuid), CAST(:user AS uuid), CAST(:old AS jsonb),
              CAST(:new AS jsonb), :description, :actor_type, :actor_label)
    """),
    {
      "user": str(decided_by),
      "company": str(company_id),
      "action": "UPDATE" if old else "INSERT",
      "table": table,
      "record": str(record_id) if record_id is not None else new["id"],
      "old": json.dumps(old) if old else None,
      "new": json.dumps(new),
      "description": description,
      **actor,
    },
  )
