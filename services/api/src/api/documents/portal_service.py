"""The company's supplier portals (src/lib/inkorg/portal-service.ts, documents.api.07).

Each answers the PortalOutcome `{ok: True, data}` or `{ok: False, code}` (INKORG_PORTAL_NOT_FOUND,
INKORG_PORTAL_URL_INVALID, INKORG_PORTAL_PURCHASE_NOT_FOUND, INKORG_PORTAL_NO_SUPPLIER); the list answers the rows.
Stubs (PLAN 4.10): documents.api.07 ports portal-service.ts with receipt-hunt's company-portals; needed by
documents.api.04 (the /inkorg/portals routes).
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def list_company_portals(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  raise PortStub("src/lib/inkorg/portal-service.ts:listCompanyPortals")


async def create_company_portal(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any]) -> dict[str, Any]:
  """`input_` is `{transactionId, url}`."""
  raise PortStub("src/lib/inkorg/portal-service.ts:createCompanyPortal")


async def update_company_portal(session: AsyncSession, company_id: Any, portal_id: str, url: str) -> dict[str, Any]:
  raise PortStub("src/lib/inkorg/portal-service.ts:updateCompanyPortal")


async def delete_company_portal(session: AsyncSession, company_id: Any, portal_id: str) -> dict[str, Any]:
  raise PortStub("src/lib/inkorg/portal-service.ts:deleteCompanyPortal")
