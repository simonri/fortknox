"""The company's own portals (public.company_portals), read once per request by every reader that resolves a purchase's
portal: the Inkorg's purchases and expectations, and Kvittojakten's worklist (port of
src/lib/receipt-hunt/company-portals-read.ts, ported early by purchasing.delta.06).

A failed read answers no company portals rather than failing the reader: the directory still answers.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.documents import repository
from api.expenses.receipt_hunt.company_portals import CompanyPortal

log = create_logger("receipt-hunt/company-portals")


async def read_company_portals(session: AsyncSession, company_id: Any) -> list[CompanyPortal]:
  """Every company_portals row of the company, in id order; [] when the read fails (directory only)."""
  read = await repository.fetch(
    session,
    "SELECT id, counterparty_key, vendor_name, url FROM company_portals WHERE company_id = CAST(CAST(:c AS text) AS uuid) ORDER BY id",
    {"c": str(company_id)},
  )
  if read.error is not None:
    log.warn("company portals read failed: directory only", {"companyId": str(company_id), "error": read.error.get("message")})
    return []
  return [{"id": str(r["id"]), "counterparty_key": r["counterparty_key"], "vendor_name": r["vendor_name"], "url": r["url"]} for r in read.rows]
