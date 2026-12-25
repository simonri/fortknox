"""Årets resultat as every surface reports it, side by side (port of src/lib/reports/statement-reconciliation.ts).

The ledger and the statutory figure describe the position after bokslut and must agree (bar öre truncation): a gap in a closed
year is a bug or an unfinished bokslut. The operational resultaträkning reports the result before bokslutsdispositioner and skatt,
so its gap is explained, not flagged (#1051)."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_number
from api.companies.entity_type import is_entity_type, uses_ink2
from api.reports import income_statement, trial_balance
from api.reports.repository import ReportRepository
from api.tax.ink2 import engine as ink2_engine
from api.tax.ne_bilaga import engine as ne_engine

TOLERANCE_KR = 2
"""Öre truncation across a form can legitimately accumulate a krona or two."""
PERIOD_NOT_FOUND = "Fiscal period not found"


def _figure(surface: str, family: str, result: int | None, note: str | None = None) -> dict[str, Any]:
  return {"surface": surface, "family": family, "aretsResultat": result, **({} if note is None else {"note": note})}


async def reconcile_statements(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """reconcileStatements: {fiscalYear {id, name, start, end, isClosed}, figures [{surface, family, aretsResultat (whole kronor,
  None when the surface cannot produce one), note?}], disagreements, isReconciled}."""
  period = await ReportRepository(session).fiscal_period(company_id, fiscal_period_id)
  if period is None:
    raise LookupError(PERIOD_NOT_FOUND)
  closed = period["is_closed"]
  booked = await _booked_result(session, company_id, fiscal_period_id)
  not_closed = None if closed else "Räkenskapsåret är inte stängt, så resultatet ligger kvar på resultatkontona."
  statutory, disagreements = await _statutory_figure(session, company_id, fiscal_period_id)
  statement = await income_statement.generate_income_statement(session, company_id, fiscal_period_id)
  figures = [
    _figure("Bokfört resultat (konto 2099)", "ledger", booked, not_closed),
    statutory,
    _figure("Resultaträkning", "operational", int(statement["net_result"]), "Visar resultatet före bokslutsdispositioner och skatt."),
  ]
  declared = statutory["aretsResultat"]
  if closed and declared is not None and abs(declared - booked) > TOLERANCE_KR:
    disagreements.append(
      f"{statutory['surface']} visar {js_number(declared)} kr medan bokföringen visar {booked} kr på konto 2099. "  # noqa: ISC002
      "Deklarationen stämmer inte med det fastställda bokslutet."
    )
  return {
    "fiscalYear": {"id": str(period["id"]), "name": period["name"], "start": period["period_start"], "end": period["period_end"], "isClosed": closed},
    "figures": figures,
    "disagreements": disagreements,
    "isReconciled": not disagreements,
  }


async def _booked_result(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> int:
  """Konto 2099 in the closed books, in whole kronor. Under K2 it holds only the current year's result: the prior year's is moved
  to 2098 by the next year's resultatdisposition."""
  balance = await trial_balance.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  return next((int(r["closing_credit"] - r["closing_debit"]) for r in balance["rows"] if r["account_number"] == "2099"), 0)


async def _statutory_figure(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> tuple[dict[str, Any], list[str]]:
  """The declaration that applies to the company's form, chosen by entity type and never by catching a generator's failure: a
  declaration that applies but cannot be produced is a finding, not an absence."""
  entity_type = await _entity_type(session, company_id)
  files_ink2 = is_entity_type(entity_type) and uses_ink2(entity_type)
  if not files_ink2 and entity_type != "enskild_firma":
    return _figure("Deklaration", "statutory", None, "Ingen deklarationsblankett stöds för den här företagsformen."), []
  surface = "INK2R (3.26/3.27)" if files_ink2 else "NE-bilaga (R11)"
  try:
    async with session.begin_nested():
      if files_ink2:
        ink2r = (await ink2_engine.generate_ink2_declaration(session, company_id, fiscal_period_id))["ink2r"]
        return _figure(surface, "statutory", ink2r["7450"] - ink2r["7550"]), []
      ne = await ne_engine.generate_ne_declaration(session, company_id, fiscal_period_id)
    note = "NE-bilagan redovisar resultatet före skatt; skatten beskattas hos ägaren."
    return _figure(surface, "statutory", ne["rutor"]["R11"], note), []
  except Exception as error:
    figure = _figure(surface, "statutory", None, f"Deklarationen kunde inte genereras: {error}")
    return figure, [f"Deklarationen kunde inte genereras och kan därför inte stämmas av mot bokföringen: {error}"]


async def _entity_type(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The settings' entity type, else the company's own, as the declaration engines resolve it. A failed read raises: read as "no
  entity type" it would report the year as reconciled."""
  settings = await ReportRepository(session).company_settings(company_id)
  if settings and settings["entity_type"]:
    return settings["entity_type"]
  return (await session.execute(text("SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one()
