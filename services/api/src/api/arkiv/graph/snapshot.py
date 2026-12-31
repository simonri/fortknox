"""One stored graph per company (port of src/lib/arkiv/graph/snapshot.ts; refreshStaleGraphs is arkiv.api.02 part 2's), so the page
and the agent read the same picture at the same instant and serving it costs one row. The nightly lint rebuilds it; the
pipeline marks it stale when a document lands; a read older than MAX_AGE_HOURS, marked stale, or drawn by an older builder,
rebuilds on the way out."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.arkiv.graph.build import GRAPH_VERSION, build_company_graph
from api.arkiv.graph.types import CompanyGraph
from api.common.dates import today_iso_stockholm
from api.common.db_error import db_error
from api.common.logger import create_logger

log = create_logger("arkiv/graph")

MAX_AGE_HOURS = 24


async def refresh_company_graph(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> CompanyGraph:
  graph = await build_company_graph(session, company_id, today or today_iso_stockholm())
  saved = await repository.save_graph_snapshot(session, company_id, graph)
  if saved.error is not None:
    log.warn("graph snapshot not saved", {"companyId": str(company_id), "reason": saved.error["message"]})
  return graph


async def get_company_graph(session: AsyncSession, company_id: UUID | str, *, max_age_hours: float = MAX_AGE_HOURS, today: str | None = None) -> CompanyGraph:
  found = await repository.graph_snapshot(session, company_id)
  if found.error is not None:
    raise db_error(found.error, "graph snapshot fetch failed")
  row = found.first
  if row and not row["stale"] and isinstance(row["graph"], dict) and row["graph"].get("version") == GRAPH_VERSION:
    if datetime.now(UTC) - row["computed_at"] < timedelta(hours=max_age_hours):
      return row["graph"]
  return await refresh_company_graph(session, company_id, today)


async def mark_company_graph_stale(session: AsyncSession, company_id: UUID | str) -> None:
  """A document landed or a derivation ran: the next read rebuilds. Never raises."""
  try:
    marked = await repository.mark_graph_stale(session, company_id)
    if marked.error is not None:
      log.warn("graph snapshot not marked stale", {"companyId": str(company_id), "reason": marked.error["message"]})
  except Exception as err:
    log.warn("graph snapshot not marked stale", {"companyId": str(company_id), "reason": str(err)})
