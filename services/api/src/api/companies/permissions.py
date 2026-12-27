"""Permission checks (PLAN 4.2): the RLS helper predicates of Accounted as service-level checks.

Accounted's policies called SQL helpers with the caller from the JWT (`auth.uid()`). Here the caller is explicit, or,
when `user_id` is omitted, the transaction's `app.current_user_id()` (the request's user, as the triggers see it).

- `user_company_ids` / `is_company_member`: the companies a user is a current member of (archived companies excluded),
  never as an invoicer: that role starts from nothing and is given back only what invoicing reads (20261027130000).
- `invoicer_company_ids`: the companies a user is an invoicer of, for the reads that role is given back
  (`api.companies.scoping.company_scope`).
- `user_is_company_admin`: owner or admin of the company (the admin-only write policies).
- `caller_can_write_company`: a member who is neither a viewer nor an invoicer (enforce_company_writer_role's
  predicate).
- `user_team_ids`: teams the user created or is a member of.
- `user_is_team_admin`: owner/admin of the team, or its creator.

Three of these also stay in SQL because kept triggers call them (user_company_ids via caller_is_company_member,
caller_can_write_company via enforce_company_writer_role, user_is_team_admin via enforce_team_member_role_transitions,
user_is_company_admin via cash_accounts_payee_admin_only); the SQL and these functions must agree, which
tests/tenancy/test_permissions.py asserts.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The caller: the explicit user, or the transaction's app.user_id.
_CALLER = "coalesce(CAST(:u AS uuid), app.current_user_id())"


def _params(user_id: UUID | None, **extra: object) -> dict[str, object]:
  return {"u": str(user_id) if user_id is not None else None, **extra}


async def user_company_ids(session: AsyncSession, user_id: UUID | None = None) -> list[UUID]:
  rows = await session.execute(
    text(f"""
      SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = {_CALLER} AND cm.role <> 'invoicer' AND c.archived_at IS NULL
    """),
    _params(user_id),
  )
  return list(rows.scalars().all())


async def invoicer_company_ids(session: AsyncSession, user_id: UUID | None = None) -> list[UUID]:
  rows = await session.execute(
    text(f"""
      SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = {_CALLER} AND cm.role = 'invoicer' AND c.archived_at IS NULL
    """),
    _params(user_id),
  )
  return list(rows.scalars().all())


async def is_company_member(session: AsyncSession, company_id: UUID, user_id: UUID | None = None) -> bool:
  row = await session.execute(
    text(f"""
      SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = {_CALLER} AND cm.company_id = :c AND cm.role <> 'invoicer' AND c.archived_at IS NULL
      LIMIT 1
    """),
    _params(user_id, c=company_id),
  )
  return row.first() is not None


async def user_is_company_admin(session: AsyncSession, company_id: UUID, user_id: UUID | None = None) -> bool:
  row = await session.execute(
    text(f"SELECT 1 FROM company_members cm WHERE cm.company_id = :c AND cm.user_id = {_CALLER} AND cm.role IN ('owner', 'admin') LIMIT 1"),
    _params(user_id, c=company_id),
  )
  return row.first() is not None


async def caller_can_write_company(session: AsyncSession, company_id: UUID | None, user_id: UUID | None = None) -> bool:
  if company_id is None:
    return False
  row = await session.execute(
    text(f"SELECT 1 FROM company_members cm WHERE cm.user_id = {_CALLER} AND cm.company_id = :c AND cm.role NOT IN ('viewer', 'invoicer') LIMIT 1"),
    _params(user_id, c=company_id),
  )
  return row.first() is not None


async def user_team_ids(session: AsyncSession, user_id: UUID | None = None) -> list[UUID]:
  rows = await session.execute(
    text(f"""
      SELECT id FROM teams WHERE created_by = {_CALLER}
      UNION
      SELECT team_id FROM team_members WHERE user_id = {_CALLER}
    """),
    _params(user_id),
  )
  return list(rows.scalars().all())


async def user_is_team_admin(session: AsyncSession, team_id: UUID, user_id: UUID | None = None) -> bool:
  row = await session.execute(
    text(f"""
      SELECT EXISTS (
        SELECT 1 FROM team_members tm WHERE tm.team_id = :t AND tm.user_id = {_CALLER} AND tm.role IN ('owner', 'admin')
      ) OR EXISTS (
        SELECT 1 FROM teams t WHERE t.id = :t AND t.created_by = {_CALLER}
      )
    """),
    _params(user_id, t=team_id),
  )
  return bool(row.scalar_one())
