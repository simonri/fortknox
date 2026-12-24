"""The kontantmetoden year-end cut-off facts of one VAT period (src/lib/vat/kontantmetod-cutoff-vat-facts.ts, #3440), for the
momsdeklaration checks KONTANTMETOD_CUTOFF_INCOMPLETE and LEGACY_KONTANTMETOD_VANDNING.

Under kontantmetoden (bokslutsmetoden) the moms on invoices still unpaid at the fiscal year end belongs to the VAT period that
contains the year end: the cut-off books it there. Filing that period before the cut-off is posted leaves the moms out, and
posting it afterwards needs a rättad momsdeklaration. So the declaration warns while the cut-off of a fiscal year ending
inside the period is incomplete. A WARNING, never a gate: manual filing stays ungated.

Cheap for almost every company: one settings read, and the assessment runs only for a cash company with an open fiscal year
ending inside the period.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import kontantmetod_cutoff, period_service
from api.bookkeeping.rows import pg_row
from api.common.dates import add_days_iso
from api.common.logger import create_logger
from api.common.shared_types import KontantmetodCutoffVatFacts, KontantmetodCutoffVatFactsIncompleteYearEnd
from api.companies.entity_type import resolve_company_entity_type
from api.vat.filing_settings_repository import KontantmetodCutoffFactsRepository

log = create_logger("kontantmetod-cutoff-vat-facts")

_LEGACY_KINDS = ("receivable", "receivable_reversal", "payable", "payable_reversal")


async def fetch_kontantmetod_cutoff_vat_facts(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> KontantmetodCutoffVatFacts | None:
  """fetchKontantmetodCutoffVatFacts: the facts for the VAT period [start, end], or None for a company that does not use
  kontantmetoden. Never raises: a failed read comes back as `unavailable`, which the check turns into its own warning."""
  try:
    async with session.begin_nested():
      return await _read_facts(session, company_id, start, end)
  except Exception as err:
    log.warn("kontantmetod cut-off facts for the VAT period could not be read", {"companyId": str(company_id), "start": start, "end": end, "error": str(err)})
    return {"incompleteYearEnds": [], "legacyCutoffPeriodEnds": [], "unavailable": True}


async def _read_facts(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> KontantmetodCutoffVatFacts | None:
  repository = KontantmetodCutoffFactsRepository(session, company_id)
  settings = await repository.get_settings()
  if settings is None or settings["accounting_method"] != "cash":
    return None
  years = [pg_row(row) for row in await repository.list_fiscal_years_ending_in(start, end)]
  legacy_ends = {
    add_days_iso(marker["entry_date"], -1) if marker["kind"].endswith("_reversal") else marker["entry_date"]
    for marker in map(pg_row, await repository.list_posted_markers(_LEGACY_KINDS, start, end))
  }

  # A closed fiscal year can take no cut-off any more (readiness skips it for the same reason), so it is not warned about.
  open_years = [year for year in years if not year["is_closed"]]
  incomplete: list[KontantmetodCutoffVatFactsIncompleteYearEnd] = []
  if open_years:
    entity_type = await resolve_company_entity_type(session, company_id, settings["entity_type"])
    for year in open_years:
      following = await period_service.find_next_period(session, company_id, year["id"])
      assessment = await kontantmetod_cutoff.assess_kontantmetod_cutoff(session, company_id, year, str(following["id"]) if following else None, entity_type)
      if not assessment.complete:
        incomplete.append({"fiscal_period_id": year["id"], "period_end": year["period_end"]})
  return {"incompleteYearEnds": sorted(incomplete, key=lambda year: year["period_end"]), "legacyCutoffPeriodEnds": sorted(legacy_ends)}
