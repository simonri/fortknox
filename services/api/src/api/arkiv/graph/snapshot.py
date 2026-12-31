"""The company graph's stored build (port of src/lib/arkiv/graph/snapshot.ts, markCompanyGraphStale; the rest is
arkiv.api.02's)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.common.logger import create_logger

log = create_logger("arkiv/graph")


async def mark_company_graph_stale(session: AsyncSession, company_id: UUID | str) -> None:
  """A document landed or a derivation ran: the next read rebuilds. Never raises."""
  try:
    marked = await repository.mark_graph_stale(session, company_id)
    if marked.error is not None:
      log.warn("graph snapshot not marked stale", {"companyId": str(company_id), "reason": marked.error["message"]})
  except Exception as err:
    log.warn("graph snapshot not marked stale", {"companyId": str(company_id), "reason": str(err)})
