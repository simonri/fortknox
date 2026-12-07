"""Company context (port of src/lib/company/context.ts; getActiveCompanyId and CompanyContextError live in
api.companies.active_company, ported early by tenancy.api.01, and are re-exported here).

Accounted's legacy cookies are not set here: `gnubok-company-id` was a write-only hint nothing read, and the
`gnubok-company-picked` session marker is the web app's to keep (DECISIONS.md, tenancy.api.03).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.active_company import ActiveCompanyFacts, CompanyContextError, get_active_company_id
from api.companies.entitlements import is_membership_active
from api.companies.entity_type import EntityType

__all__ = [
  "COMPANY_PICKED_COOKIE",
  "ActiveCompanyFacts",
  "CompanyContextError",
  "get_active_company_id",
  "get_company_display_name",
  "get_company_entity_type",
  "get_user_companies",
  "require_company_id",
  "set_active_company",
]

# Session marker for an EXPLICIT company choice (WL byrå landing): a pre-existing wire identifier, kept for the web
# app that sets it after a deliberate switch.
COMPANY_PICKED_COOKIE = "gnubok-company-picked"


async def _read_or_none(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  """`.maybeSingle()` whose returned error the TS ignored: a failed read is no row."""
  try:
    async with session.begin_nested():
      return (await session.execute(text(sql), params)).scalar_one_or_none()
  except SQLAlchemyError:
    return None


async def get_company_entity_type(session: AsyncSession, company_id: UUID | str) -> EntityType | None:
  """A company's effective form: company_settings.entity_type (read-primary), else companies.entity_type; None only
  when the company can't be found."""
  settings_type = await _read_or_none(session, "SELECT entity_type FROM company_settings WHERE company_id = :c", {"c": company_id})
  if settings_type:
    return settings_type
  return await _read_or_none(session, "SELECT entity_type FROM companies WHERE id = :c", {"c": company_id})


async def get_company_display_name(session: AsyncSession, company_id: UUID | str) -> str | None:
  """A company's current display name: company_settings.company_name (what Settings edits and the invoice PDF
  renders), else companies.name for a company whose settings name is blank. Every non-blank settings name is mirrored
  onto companies.name by a trigger (Accounted migration 20261015201209), so the two agree; before it, a rename left
  companies.name at the onboarding name."""
  name = await _read_or_none(session, "SELECT company_name FROM company_settings WHERE company_id = :c", {"c": company_id})
  if name:
    return name
  return await _read_or_none(session, "SELECT name FROM companies WHERE id = :c", {"c": company_id})


async def get_user_companies(session: AsyncSession, user_id: UUID | str) -> list[dict[str, Any]]:
  """Every membership of the user with its company (id, name, org_number, entity_type, archived_at, created_at,
  team_id), in membership-id order. Archived companies are included; read errors propagate."""
  rows = (
    await session.execute(
      text("""
        SELECT cm.id, cm.company_id, cm.role, cm.joined_at,
               c.id AS c_id, c.name, c.org_number, c.entity_type, c.archived_at, c.created_at, c.team_id
        FROM company_members cm LEFT JOIN companies c ON c.id = cm.company_id
        WHERE cm.user_id = :u
        ORDER BY cm.id ASC
      """),
      {"u": user_id},
    )
  ).all()
  return [
    {
      "id": row.id,
      "company_id": row.company_id,
      "role": row.role,
      "joined_at": row.joined_at,
      "companies": None
      if row.c_id is None
      else {
        "id": row.c_id,
        "name": row.name,
        "org_number": row.org_number,
        "entity_type": row.entity_type,
        "archived_at": row.archived_at,
        "created_at": row.created_at,
        "team_id": row.team_id,
      },
    }
    for row in rows
  ]


async def set_active_company(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> None:
  """Make `company_id` the user's active company (user_preferences.active_company_id, the authoritative value).

  Raises CompanyContextError: 'not_member' without a membership, 'company_locked' when the multi-user seat gate has
  frozen the company for this (non-owner) membership, 'persist_failed' when the write failed or did not read back."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT company_id, role FROM company_members WHERE company_id = :c AND user_id = :u LIMIT 2"),
          {"c": company_id, "u": user_id},
        )
      ).all()
  except SQLAlchemyError:
    rows = []
  # `.single()`: anything but exactly one row reads as none.
  membership = rows[0] if len(rows) == 1 else None
  if membership is None:
    raise CompanyContextError("User is not a member of this company", "not_member")

  # A non-owner may not switch INTO a company frozen for them: the preference would stick and every later gated
  # resolution would silently bounce them elsewhere.
  if not await is_membership_active(session, company_id, membership.role):
    raise CompanyContextError("Company is frozen for this membership: multi-user access requires a paid plan", "company_locked")

  # The write is verified by reading it back (#701).
  try:
    async with session.begin_nested():
      persisted = (
        await session.execute(
          text("""
            INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
            ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
            RETURNING active_company_id
          """),
          {"u": user_id, "c": company_id},
        )
      ).scalar_one_or_none()
  except SQLAlchemyError as e:
    raise CompanyContextError(f"Failed to persist active company: {e}", "persist_failed") from e
  if persisted is None or str(persisted) != str(company_id):
    raise CompanyContextError("Active company write did not persist", "persist_failed")


async def require_company_id(session: AsyncSession, user_id: UUID | str, facts: ActiveCompanyFacts | None = None) -> UUID:
  """The active company for an API route; raises when none can be resolved. `facts`, when given, is filled with what
  the resolution reported (the caller's role)."""
  company_id = await get_active_company_id(session, user_id, facts)  # type: ignore[arg-type]
  if not company_id:
    raise RuntimeError("No company context")
  return company_id
