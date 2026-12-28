"""The prefilled agenda of a meeting (src/lib/bolaget/meetings/template.ts, corporate.api.03).

load_annual_report_proposal is ported ahead with the disposition sentence it reads (corporate.api.02); the templates are
corporate.api.03's."""

from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.corporate.disposition_sentence import proposal_text_without_amounts
from api.corporate.meetings import repository
from api.money import from_double, to_double


class DispositionAmounts(TypedDict):
  total: Decimal
  carried_forward: Decimal


class AnnualReportProposal(TypedDict):
  """The board's proposal for the year, from the årsredovisning."""

  version_id: str | None
  resultatdisposition: str | None
  proposed_dividend: Decimal
  amounts: DispositionAmounts | None


def _disposition_amounts(amounts: Any) -> DispositionAmounts | None:
  if not isinstance(amounts, dict):
    return None
  total, carried = amounts.get("total"), amounts.get("carried_forward")
  if type(total) not in (int, float) or type(carried) not in (int, float):
    return None
  return {"total": from_double(to_double(total)), "carried_forward": from_double(to_double(carried))}


async def load_annual_report_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> AnnualReportProposal | None:
  """The board's proposal for the year: from the latest årsredovisning version that is not superseded (its report_data is what the board
  signed), else from the narrative (the proposal and dividend the user entered)."""
  version = await repository.latest_annual_report(session, company_id, fiscal_period_id)
  report = (version[1] or {}).get("forvaltningsberattelse") if version else None
  if version and report:
    return {
      "version_id": version[0],
      "resultatdisposition": report.get("resultatdisposition"),
      "proposed_dividend": from_double(to_double(report.get("proposed_dividend") or 0)),
      "amounts": _disposition_amounts(report.get("resultatdisposition_amounts")),
    }
  narrative = await repository.narrative_proposal(session, company_id, fiscal_period_id)
  if narrative is None:
    return None
  text, dividend = narrative
  proposed = dividend if dividend is not None else Decimal(0)
  return {"version_id": None, "resultatdisposition": proposal_text_without_amounts(text, proposed), "proposed_dividend": proposed, "amounts": None}
