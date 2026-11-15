"""Port of the SQL RPC public.get_dashboard_nav_flags(p_company_id) (migrations 20260826120000 and
20260909100200_get_dashboard_nav_flags_zettle).

The two booleans the dashboard layout needs to decide whether to render the Webshop and Körjournal nav rows, in one
round trip. The SQL function was SECURITY INVOKER, so RLS on the five tables made a caller who is not a member of the
company see (false, false). Fortknox has no RLS: the same answer comes from public.caller_is_company_member(), which
reads the caller from app.user_id (the request's DBContext).

The caller, src/lib/dashboard/nav-flags.ts (getDashboardNavFlags, with its expense-claims probe and the pre-RPC
fallback), belongs to reports and calls this.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class DashboardNavFlagsRow:
  has_webshop: bool
  has_mileage_trips: bool


_QUERY = text("""
  SELECT
    public.caller_is_company_member(CAST(:company_id AS uuid)) AND (
      EXISTS (SELECT 1 FROM woocommerce_connections w WHERE w.company_id = :company_id AND w.status = 'active')
      OR EXISTS (SELECT 1 FROM shopify_connections s WHERE s.company_id = :company_id AND s.status = 'active')
      OR EXISTS (SELECT 1 FROM zettle_connections z WHERE z.company_id = :company_id AND z.status = 'active')
      OR EXISTS (SELECT 1 FROM webshop_orders o WHERE o.company_id = :company_id)
    ) AS has_webshop,
    public.caller_is_company_member(CAST(:company_id AS uuid))
      AND EXISTS (SELECT 1 FROM mileage_trips m WHERE m.company_id = :company_id) AS has_mileage_trips
""")


async def get_dashboard_nav_flags(session: AsyncSession, company_id: UUID) -> DashboardNavFlagsRow:
  row = (await session.execute(_QUERY, {"company_id": company_id})).one()
  return DashboardNavFlagsRow(has_webshop=bool(row.has_webshop), has_mileage_trips=bool(row.has_mileage_trips))
