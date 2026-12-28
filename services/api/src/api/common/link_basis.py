"""The link basis a SQL link writer records (port of public.resolve_link_basis, 20261016180100).

Accounted's SQL writers (bulk_book_transactions, match_batch_allocate, create_expense_payout_batch,
link_invoice_to_voucher, relink_stranded_transactions, ...) name a door basis and resolve it against the actor: the
passed actor type, else the session's actor setting (gnubok.actor_type, which Fortknox spells app.actor_type, PLAN 4.1
step 3). A person-shaped door becomes client_asserted on a machine credential and system_derived on cron or system.
It is the SQL twin of resolveLinkBasis (src/lib/links/link-basis.ts) without the pending-operation scope. It never
raises: a value outside the door vocabulary resolves to None.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.common.db.context import current_db_context

DOOR_LINK_BASES = frozenset(
  {"user_confirmed", "user_created", "rule_ocr_reference", "rule_amount_date", "rule_counterparty", "import_carried_over", "system_derived"}
)
_PERSON_DOORS = frozenset({"user_confirmed", "user_created"})
_MACHINE_ACTORS = frozenset({"api_key", "mcp_oauth", "service_account", "agent_chat"})
_SYSTEM_ACTORS = frozenset({"cron", "system"})


def door_link_basis(door: str | None, actor: str | None) -> str | None:
  """The CASE of resolve_link_basis, for an actor already resolved (None or '' for no actor)."""
  if door is None or door not in DOOR_LINK_BASES:
    return None
  if door not in _PERSON_DOORS:
    return door
  if actor in _MACHINE_ACTORS:
    return "client_asserted"
  if actor in _SYSTEM_ACTORS:
    return "system_derived"
  return door


async def resolve_link_basis(session: AsyncSession, door: str | None, actor_type: str | None = None) -> str | None:
  """resolve_link_basis(p_door, p_actor_type): a passed actor wins; an empty or missing one falls back to the
  transaction's app.actor_type setting."""
  actor = actor_type or None
  if actor is None:
    actor = (await session.execute(text("SELECT NULLIF(pg_catalog.current_setting('app.actor_type', true), '')"))).scalar_one()
  return door_link_basis(door, actor)


async def commit_actor_link_basis(session: AsyncSession, door: str) -> str | None:
  """resolve_link_basis(door, p_actor_type) as a posting function's port calls it: the commit actor, else the session's
  actor setting. A system session with no user only marks the service door, which carried no actor setting in Accounted."""
  actor = get_actor()
  ctx = current_db_context(session)
  if actor is None and ctx is not None and ctx.user_id is None and ctx.actor_type == "system":
    return door_link_basis(door, None)
  return await resolve_link_basis(session, door, actor.type if actor is not None else None)
