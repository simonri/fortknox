"""The one write of a company's data choices: the port of Accounted's set_company_data_choice RPC (migration
20261021170000_legal_acceptances_and_data_choices.sql), with its helper service_account_actor_is_admin
(20261016120000_service_accounts.sql). Stored like a package switch in company_capability_config:

- 'ai': absent or enabled, AI processing runs; enabled = false turns every model call for the company off.
- 'data:pooling': absent or enabled, the company's anonymous patterns join the shared ones; enabled = false opts out.
- 'data:contribution': only enabled = true counts. Off by default.

Re-checks that the deciding user is an owner or admin of the live company (callers run it as the service role), writes
who decided and when, and the audit_log row behandlingshistorik reads. A choice equal to the current state, the
default included, writes nothing.
"""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DATA_CHOICE_KEYS = ("ai", "data:pooling", "data:contribution")
_ACTOR_TYPES = ("user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account")


async def service_account_actor_is_admin(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> bool:
  return bool(
    (
      await session.execute(
        text("""
          SELECT EXISTS (
            SELECT 1
            FROM company_members cm
            JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
            WHERE cm.company_id = CAST(:c AS uuid)
              AND cm.user_id = CAST(:u AS uuid)
              AND cm.role IN ('owner', 'admin')
          )
        """),
        {"c": str(company_id), "u": str(user_id)},
      )
    ).scalar_one()
  )


async def set_company_data_choice(
  session: AsyncSession,
  company_id: UUID | str,
  key: str | None,
  enabled: bool | None,
  decided_by: UUID | str | None,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> dict[str, Any]:
  if key is None or key not in DATA_CHOICE_KEYS:
    return {"ok": False, "code": "DATA_CHOICE_UNKNOWN"}
  if enabled is None:
    raise ValueError("set_company_data_choice: p_enabled is required")
  if decided_by is None or not await service_account_actor_is_admin(session, company_id, decided_by):
    return {"ok": False, "code": "DATA_CHOICE_ADMIN_REQUIRED"}

  # What no row means: AI and pooling are on, contribution is off.
  default = key != "data:contribution"
  params = {"c": str(company_id), "k": key}

  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('company-data-choice:' || CAST(CAST(:c AS uuid) AS text) || ':' || CAST(:k AS text), 0))"), params
  )
  old = (
    await session.execute(
      text("""
        SELECT id, enabled, to_jsonb(cfg) AS state
        FROM company_capability_config cfg
        WHERE company_id = CAST(:c AS uuid) AND capability_key = :k
        FOR UPDATE
      """),
      params,
    )
  ).one_or_none()

  if (old is not None and old.enabled == enabled) or (old is None and enabled == default):
    return {"ok": True, "unchanged": True, "key": key, "enabled": enabled}

  resolved_actor_type = actor_type if actor_type in _ACTOR_TYPES else "user"
  label = (actor_label[:200] or None) if actor_label is not None else None

  new = (
    await session.execute(
      text("""
        INSERT INTO company_capability_config AS cfg (
          company_id, capability_key, enabled, source, decided_by, decided_actor_type, decided_actor_label,
          decided_at, pending_operation_id
        )
        VALUES (CAST(:c AS uuid), :k, :e, 'company', CAST(:u AS uuid), :at, :al, now(), NULL)
        ON CONFLICT (company_id, capability_key) DO UPDATE
           SET enabled = EXCLUDED.enabled,
               source = EXCLUDED.source,
               decided_by = EXCLUDED.decided_by,
               decided_actor_type = EXCLUDED.decided_actor_type,
               decided_actor_label = EXCLUDED.decided_actor_label,
               decided_at = EXCLUDED.decided_at,
               pending_operation_id = EXCLUDED.pending_operation_id
        RETURNING cfg.id, cfg.decided_at, to_jsonb(cfg) AS state
      """),
      {**params, "e": enabled, "u": str(decided_by), "at": resolved_actor_type, "al": label},
    )
  ).one()

  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state,
                             description, actor_type, actor_label)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :action, 'company_capability_config', :r, CAST(:u AS uuid),
              CAST(:old AS jsonb), CAST(:new AS jsonb), :d, :at, :al)
    """),
    {
      "u": str(decided_by),
      "c": str(company_id),
      "action": "INSERT" if old is None else "UPDATE",
      "r": new.id,
      "old": None if old is None else json.dumps(old.state),
      "new": json.dumps(new.state),
      "d": ("Switched data choice on: " if enabled else "Switched data choice off: ") + key,
      "at": resolved_actor_type,
      "al": label,
    },
  )

  return {
    "ok": True,
    "unchanged": False,
    "key": key,
    "enabled": enabled,
    "previous_enabled": old.enabled if old is not None else default,
    "capability_config_id": str(new.id),
    "decided_at": new.state["decided_at"],
  }
