"""The export window for a deleted company (port of src/lib/company/deleted-company-export.ts; terms v2, point 9.3).

Deleting a company archives it (POST /api/company/{id}/delete): it is hidden at once, because every read goes through
user_company_ids(), which leaves archived companies out. For the months below, the people who could download its full
archive before (owners and admins, as in GET /api/reports/full-archive) can still download it from Säkerhet, read
only. After that the window closes and nobody reaches the company any more: its accounting records stay sealed in the
database, never deleted here (BFL 7 kap. 2 §; the triggers of migration 017 forbid it anyway), until a later job
removes them when the archiving period has run out.

This is a sanctioned exception to company-archived-access (an archived company is out of reach for every caller,
api.companies.company_access), like the migration-reset archive: read only, owners and admins, a session route only
(never an API key or MCP), and only for 18 months. The retained source of a migration reset is left out: it was
replaced, not deleted, and its archive has its own route (/api/company/{id}/migration-reset/archive).

Every read here runs outside the request's company scope (plain SQL): the archived companies are out of the person's
own scope by design, so each function re-checks membership itself. Callers pass the signed-in user's id, never one
from the request.
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, TypedDict

from sqlalchemy import Row, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.events.pg_timestamptz import postgres_json_timestamptz

# How long after the deletion the archive can be downloaded, in calendar months.
DELETED_COMPANY_EXPORT_MONTHS = 18

# Roles that may download a company's full archive (same as /api/reports/full-archive).
EXPORT_ROLES = ("owner", "admin")


class DeletedCompanyExport(TypedDict):
  """The TS interface, its JSON keys: GET /account/deleted-companies answers these as they are."""

  id: str
  name: str
  # When the company was deleted (companies.archived_at), ISO timestamp as PostgREST carried it.
  archivedAt: str
  # The last Swedish calendar day the archive can be downloaded, YYYY-MM-DD.
  exportUntil: str


def _add_months_iso(iso: str, months: int) -> str:
  """addMonthsIso (lib/dates/iso.ts, platform's, not yet in api.common.dates): `months` calendar months later, the
  day clamped to the target month's last day."""
  y, m, d = (int(part) for part in iso.split("-"))
  total = y * 12 + (m - 1) + months
  year, month_index = divmod(total, 12)
  last_day = calendar.monthrange(year, month_index + 1)[1]
  return f"{year:04d}-{month_index + 1:02d}-{min(d, last_day):02d}"


def export_window_ends_on(archived_at: datetime) -> str:
  """The last day of the window: the Swedish calendar day of the deletion plus 18 months, clamped to the month's last
  day (2026-08-31 gives 2028-02-29)."""
  return _add_months_iso(today_iso_stockholm(archived_at), DELETED_COMPANY_EXPORT_MONTHS)


def is_export_window_open(archived_at: datetime, now: datetime | None = None) -> bool:
  """True while the archive can still be downloaded: up to and including export_window_ends_on."""
  return today_iso_stockholm(now) <= export_window_ends_on(archived_at)


class DeletedCompanyReadError(RuntimeError):
  """A failed read: never answered as "nothing to export"."""


async def _rows(session: AsyncSession, failure: str, sql: str, params: dict[str, object]) -> Sequence[Row[Any]]:
  try:
    async with session.begin_nested():
      return (await session.execute(text(sql), params)).all()
  except SQLAlchemyError as e:
    raise DeletedCompanyReadError(f"{failure}: {e}") from e


async def _read_reset_sources(session: AsyncSession, company_ids: list[str]) -> set[str]:
  """Of these archived companies, the ones that are the retained source of a migration reset."""
  if not company_ids:
    return set()
  rows = await _rows(
    session,
    "Failed to read migration reset sources",
    "SELECT source_company_id FROM company_migration_resets WHERE source_company_id = ANY(CAST(:ids AS uuid[]))",
    {"ids": company_ids},
  )
  return {str(r.source_company_id) for r in rows}


async def _read_display_names(session: AsyncSession, company_ids: list[str]) -> dict[str, str]:
  """The name the UI showed for the company: company_settings.company_name, else companies.name."""
  if not company_ids:
    return {}
  rows = await _rows(
    session,
    "Failed to read deleted company names",
    "SELECT company_id, company_name FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))",
    {"ids": company_ids},
  )
  return {str(r.company_id): r.company_name.strip() for r in rows if r.company_name and r.company_name.strip()}


async def list_deleted_company_exports(session: AsyncSession, user_id: object, now: datetime | None = None) -> list[DeletedCompanyExport]:
  """The deleted companies this person may still download, newest deletion first. Companies whose window has closed
  are left out. Raises on a failed read."""
  # One query from the person's memberships: a byrå consultant can belong to hundreds of companies, and only the
  # archived ones come back.
  rows = await _rows(
    session,
    "Failed to list deleted companies",
    """
      SELECT c.id, c.name, c.archived_at FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = CAST(:u AS uuid) AND cm.role = ANY(CAST(:roles AS text[])) AND c.archived_at IS NOT NULL
    """,
    {"u": str(user_id), "roles": list(EXPORT_ROLES)},
  )
  in_window = [r for r in rows if is_export_window_open(r.archived_at, now)]
  reset_sources = await _read_reset_sources(session, [str(r.id) for r in in_window])
  open_ = [r for r in in_window if str(r.id) not in reset_sources]
  names = await _read_display_names(session, [str(r.id) for r in open_])
  exports = [
    DeletedCompanyExport(
      id=str(r.id),
      name=names.get(str(r.id)) or r.name or "",
      archivedAt=postgres_json_timestamptz(r.archived_at),
      exportUntil=export_window_ends_on(r.archived_at),
    )
    for r in open_
  ]
  return sorted(exports, key=lambda e: e["archivedAt"], reverse=True)


@dataclass(frozen=True, slots=True)
class DeletedCompanyExportAccess:
  """ok with the company; or not_found (no owner/admin membership, not deleted, or a migration reset's source:
  answered alike, so nothing leaks); or window_closed with the day it closed after."""

  ok: bool
  company: DeletedCompanyExport | None = None
  reason: Literal["not_found", "window_closed"] | None = None
  export_until: str | None = None


NOT_FOUND = DeletedCompanyExportAccess(ok=False, reason="not_found")


async def authorize_deleted_company_export(
  session: AsyncSession, user_id: object, company_id: object, now: datetime | None = None
) -> DeletedCompanyExportAccess:
  """Whether this person may download the archive of this deleted company now. Raises on a failed read."""
  rows = await _rows(
    session,
    "Failed to authorize deleted company export",
    """
      SELECT cm.role, c.id, c.name, c.archived_at FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = CAST(:u AS uuid) AND cm.company_id = CAST(:c AS uuid)
    """,
    {"u": str(user_id), "c": str(company_id)},
  )
  row = rows[0] if rows else None
  if row is None or row.archived_at is None or row.role not in EXPORT_ROLES:
    return NOT_FOUND
  company_key = str(row.id)
  if company_key in await _read_reset_sources(session, [company_key]):
    return NOT_FOUND
  export_until = export_window_ends_on(row.archived_at)
  if not is_export_window_open(row.archived_at, now):
    return DeletedCompanyExportAccess(ok=False, reason="window_closed", export_until=export_until)
  names = await _read_display_names(session, [company_key])
  return DeletedCompanyExportAccess(
    ok=True,
    company=DeletedCompanyExport(
      id=company_key,
      name=names.get(company_key) or row.name or "",
      archivedAt=postgres_json_timestamptz(row.archived_at),
      exportUntil=export_until,
    ),
  )
