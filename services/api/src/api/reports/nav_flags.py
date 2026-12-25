"""The booleans that show or hide the sidebar's Webshop, Körjournal, Utlägg and Kassarapporter rows (port of
src/lib/dashboard/nav-flags.ts). They only hide nav rows, so a failed read answers False and the dashboard goes on.

Accounted fell back to single-table probes while its RPC was not deployed; the ported RPC ships with this code, so there is
nothing to fall back from."""

from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common import dashboard_nav_flags


class DashboardNavFlags(TypedDict):
  hasWebshop: bool
  """An active webshop connection or already imported webshop orders."""
  hasMileageTrips: bool
  hasExpenseClaims: bool
  hasPosSales: bool
  """A POS connection, live or ended: days fetched from a disconnected venue stay reachable."""


async def get_dashboard_nav_flags(session: AsyncSession, company_id: UUID) -> DashboardNavFlags:
  """getDashboardNavFlags"""
  webshop = trips = False
  try:
    async with session.begin_nested():
      row = await dashboard_nav_flags.get_dashboard_nav_flags(session, company_id)
    webshop, trips = row.has_webshop, row.has_mileage_trips
  except SQLAlchemyError:
    pass
  return {
    "hasWebshop": webshop,
    "hasMileageTrips": trips,
    "hasExpenseClaims": await _has_rows(session, "expense_claims", company_id),
    "hasPosSales": await _has_rows(session, "pos_connections", company_id),
  }


async def _has_rows(session: AsyncSession, table: str, company_id: UUID) -> bool:
  try:
    async with session.begin_nested():
      return bool(await session.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE company_id = :c)"), {"c": company_id}))
  except SQLAlchemyError:
    return False
