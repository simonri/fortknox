"""What a person does with the rules in the app beside accepting one (port of src/lib/grants/actions.ts and the RPCs
mark_company_grant_uses_reviewed and set_company_grants_paused), behind the Att göra section "Bokfört enligt regel":

- stage_grant_revocation stages revoke_grant. Revoking is a staged operation like creating one, so it has a receipt, an audit row and a dated
  line in behandlingshistorik; the app then approves it through the commit door every staged operation has, where revoke_company_grant
  re-checks that the approver is an owner or admin (otherwise it waits in /pending for one who is).
- mark_company_grant_uses_reviewed: the postings shown were looked at.
- set_company_grants_paused: the company's kill switch, effective at once.

The undo of a posting is not here: it is the bank line's own Ångra (POST /transactions/{id}/uncategorize), a storno through the engine, never
a delete.
"""

from collections.abc import Sequence
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.company_decisions import record_decision, recorded_actor
from api.agent.pending.stage import insert_staged_operation
from api.companies.permissions import user_is_company_admin


async def stage_grant_revocation(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, grant_id: UUID | str, user_label: str | None = None, log: Any = None
) -> dict[str, Any]:
  """`{ok: True, operationId}`, or `{ok: False, code}` for a rule the company does not have or one that is revoked already."""
  found = await session.execute(
    text("""
      SELECT id, version, counterparty_label, amount_limit_sek, revoked_at FROM company_grants
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {"id": str(grant_id), "c": str(company_id)},
  )
  grant = found.one_or_none()
  if grant is None:
    return {"ok": False, "code": "GRANT_NOT_FOUND"}
  if grant.revoked_at is not None:
    return {"ok": False, "code": "GRANT_ALREADY_REVOKED"}
  staged = await insert_staged_operation(
    session,
    {
      "company_id": company_id,
      "user_id": user_id,
      "operation_type": "revoke_grant",
      "title": f"Återkalla regel för automatisk bokföring: {grant.counterparty_label}",
      "params": {"grant_id": str(grant.id), "counterparty_label": grant.counterparty_label},
      "preview_data": {"counterparty": grant.counterparty_label, "version": grant.version, "amount_limit_sek": grant.amount_limit_sek},
      "actor": {"type": "user", "label": user_label},
    },
    log,
  )
  return {"ok": True, "operationId": str(staged["row"]["id"])}


_MAY_REVIEW: Final = text("""
  SELECT app.current_user_id() AS user_id FROM company_members
   WHERE company_id = CAST(:c AS uuid) AND user_id = app.current_user_id() AND role IN ('owner', 'admin', 'member')
""")
_MARK: Final = text("""
  UPDATE company_grant_uses SET reviewed_at = now(), reviewed_by = CAST(:user AS uuid)
   WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND status <> 'released' AND reviewed_at IS NULL
  RETURNING id
""")


async def mark_company_grant_uses_reviewed(session: AsyncSession, company_id: UUID | str, use_ids: Sequence[UUID | str]) -> dict[str, Any]:
  """The `mark_company_grant_uses_reviewed(p_company_id, p_use_ids)` RPC, as the session's user: `{ok: True, reviewed}`, how many were not
  reviewed before, or `{ok: False, code}` for a caller who does not write in the company."""
  user_id = (await session.execute(_MAY_REVIEW, {"c": str(company_id)})).scalar_one_or_none()
  if user_id is None:
    return {"ok": False, "code": "GRANT_REVIEW_FORBIDDEN"}
  if not 0 < len(use_ids) <= 500:
    return {"ok": False, "code": "GRANT_INVALID", "field": "use_ids"}
  marked = await session.execute(_MARK, {"c": str(company_id), "user": str(user_id), "ids": [str(use_id) for use_id in use_ids]})
  return {"ok": True, "reviewed": len(marked.all())}


_SWITCH: Final = text("""
  INSERT INTO company_grant_settings AS s (company_id, paused, decided_by, decided_at)
  VALUES (CAST(:c AS uuid), :paused, app.current_user_id(), now())
  ON CONFLICT (company_id) DO UPDATE SET paused = EXCLUDED.paused, decided_by = EXCLUDED.decided_by, decided_at = EXCLUDED.decided_at
  RETURNING s.decided_by, to_jsonb(s) AS state
""")


async def set_company_grants_paused(session: AsyncSession, company_id: UUID | str, paused: bool) -> dict[str, Any]:
  """The `set_company_grants_paused(p_company_id, p_paused)` RPC, as the session's user, with its audit row: `{ok: True, unchanged, paused[,
  decided_at]}`, or `{ok: False, code}` for a caller who is no owner or admin."""
  if not await user_is_company_admin(session, UUID(str(company_id))):
    return {"ok": False, "code": "GRANT_ADMIN_REQUIRED"}
  stored = text("SELECT to_jsonb(s) AS state FROM company_grant_settings s WHERE company_id = CAST(:c AS uuid) FOR UPDATE")
  old = (await session.execute(stored, {"c": str(company_id)})).scalar_one_or_none()
  if (old["paused"] if old else False) == paused:
    return {"ok": True, "unchanged": True, "paused": paused}
  new = (await session.execute(_SWITCH, {"c": str(company_id), "paused": paused})).one()
  await record_decision(
    session,
    company_id,
    new.decided_by,
    "company_grant_settings",
    old=old,
    new=new.state,
    record_id=company_id,
    description="All grants paused" if paused else "Grants resumed",
    actor=recorded_actor("user", None),
  )
  return {"ok": True, "unchanged": False, "paused": paused, "decided_at": new.state["decided_at"]}
