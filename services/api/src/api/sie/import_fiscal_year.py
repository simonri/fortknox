"""The räkenskapsår an SIE file's verifikat land in (closedPeriodRefusal, precheckFiscalPeriod and ensureFiscalPeriod of
src/lib/import/sie-import.ts). The preview shows the same verdict the import acts on."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.bookkeeping.suggest_fiscal_period import fiscal_year_name
from api.bookkeeping.validate_period_duration import check_period_duration, is_first_fiscal_period
from api.common.dates import add_days_iso
from api.common.user_facing import user_facing
from api.companies.entity_type import fiscal_year_locked_to_calendar, resolve_company_entity_type
from api.parties.rows import json_rows

log = structlog.get_logger("sie-import")


class SIEFiscalYearError(Exception):
  """The file's räkenskapsår cannot take the import. A finished Swedish sentence naming the year and the way out."""


def closed_period_refusal(period: Mapping[str, Any]) -> str | None:
  """closedPeriodRefusal: why a closed or locked year takes no imported verifikat, with the way out of each state, or None
  when it is open."""
  label = f"Räkenskapsåret {period['name']} ({period['period_start']} till {period['period_end']})"
  if period["is_closed"]:
    if period.get("closed_externally") and not period.get("closing_entry_id"):
      return (
        f"{label} är markerat som avslutat i ett tidigare program och tar inte emot verifikationer. "
        + "Öppna det igen under Inställningar > Bokföring > Räkenskapsår (knappen Öppna igen), "
        + "importera filen på nytt och klarmarkera året igen efteråt."
      )
    if period.get("closing_entry_id"):
      return f"{label} är stängt med ett årsbokslut i Fortknox och tar inte emot fler verifikationer. Bokför rättelser i det öppna räkenskapsåret i stället."
    return (
      f"{label} är stängt och tar inte emot fler verifikationer. "
      + "Öppna räkenskapsåret under Inställningar > Bokföring > Räkenskapsår och importera sedan filen på nytt."
    )
  if period["locked_at"]:
    return f"{label} är låst. Lås upp det under Inställningar > Bokföring > Räkenskapsår och importera sedan filen på nytt."
  return None


async def precheck_fiscal_period(session: AsyncSession, company_id: UUID | str, start_date: str, end_date: str) -> dict[str, Any]:
  """precheckFiscalPeriod: how the file's räkenskapsår relates to the company's, without writing.

  - match: an open year contains the file's.
  - create: none overlaps, or only an empty open one (seeded at onboarding), which the new year replaces.
  - conflict: a closed or locked year contains the file's, or one with content overlaps it. Reusing that one would book
    verifikat outside their year's dates (BFL 5 kap.: verifikationsnummer per räkenskapsår).
  - invalid: BFL 3 kap. permits no such year. Judged last, so a conflict is what the reader hears of first."""
  dates = {"c": company_id, "s": start_date, "e": end_date}
  containing = json_rows(
    await attempt(
      session,
      "SELECT id, name, period_start, period_end, is_closed, locked_at, closed_externally, closing_entry_id FROM fiscal_periods "
      + "WHERE company_id = :c AND period_start <= CAST(CAST(:s AS text) AS date) AND period_end >= CAST(CAST(:e AS text) AS date) LIMIT 2",
      dates,
    )
  )
  if len(containing) == 1:
    refusal = closed_period_refusal(containing[0])
    if refusal is not None:
      return {"verdict": "conflict", "existingPeriod": _period_ref(containing[0]), "message": refusal}
    return {"verdict": "match", "periodId": containing[0]["id"]}

  overlapping = json_rows(
    await attempt(
      session,
      "SELECT id, period_start, period_end, name, is_closed, locked_at, opening_balances_set FROM fiscal_periods "
      + "WHERE company_id = :c AND period_start <= CAST(CAST(:e AS text) AS date) AND period_end >= CAST(CAST(:s AS text) AS date) "
      + "ORDER BY period_start DESC LIMIT 1",
      dates,
    )
  )
  if not overlapping:
    return await _check_fiscal_year_shape(session, company_id, start_date, end_date) or {"verdict": "create", "replacesEmptyPeriodId": None}

  existing = overlapping[0]
  replaceable = not (existing["is_closed"] or existing["locked_at"] or existing["opening_balances_set"]) and not await _has_entries(
    session, company_id, existing["id"]
  )
  if not replaceable:
    return {
      "verdict": "conflict",
      "existingPeriod": _period_ref(existing),
      "message": (
        f"SIE-filens räkenskapsår ({start_date} till {end_date}) överlappar men matchar inte ett befintligt räkenskapsår i Fortknox "
        + f"({existing['name']}: {existing['period_start']} till {existing['period_end']}). "
        + "Justera räkenskapsåret i Inställningar → Bokföring → Räkenskapsår så att det matchar SIE-filen exakt, "
        + "eller importera en SIE-fil som täcker exakt samma period."
      ),
    }
  return await _check_fiscal_year_shape(session, company_id, start_date, end_date, existing["id"]) or {
    "verdict": "create",
    "replacesEmptyPeriodId": existing["id"],
  }


def _period_ref(period: Mapping[str, Any]) -> dict[str, Any]:
  return {"id": period["id"], "name": period["name"], "periodStart": period["period_start"], "periodEnd": period["period_end"]}


async def _has_entries(session: AsyncSession, company_id: UUID | str, period_id: str) -> bool:
  found = await attempt(
    session,
    "SELECT id FROM journal_entries WHERE fiscal_period_id = CAST(CAST(:p AS text) AS uuid) AND company_id = :c LIMIT 1",
    {"p": period_id, "c": company_id},
  )
  return bool(found.rows)


async def _check_fiscal_year_shape(
  session: AsyncSession, company_id: UUID | str, start: str, end: str, replaced_period_id: str | None = None
) -> dict[str, Any] | None:
  """checkFiscalYearShape: the 'invalid' verdict for a year BFL 3 kap. never permits, or None. Refused rather than warned
  about: such a #RAR is malformed or merged, and nothing in the app could repair the year afterwards. The empty year the
  import replaces does not make the new one a later year."""
  recorded = await attempt(session, "SELECT id, period_start FROM fiscal_periods WHERE company_id = :c", {"c": company_id})
  if recorded.error is not None:
    raise RuntimeError(f"Failed to read fiscal periods: {db_message(recorded.error)}") from recorded.error
  issue = check_period_duration(
    start,
    end,
    is_first_period=is_first_fiscal_period(start, [row["period_start"] for row in json_rows(recorded) if row["id"] != replaced_period_id]),
    calendar_year_only=fiscal_year_locked_to_calendar(await resolve_company_entity_type(session, company_id)),
  )
  if issue is None:
    return None
  file_year = f"SIE-filens räkenskapsår ({start} till {end})"
  match issue.rule:
    case "end_not_after_start":
      message = f"{file_year} slutar inte efter att det börjar. Kontrollera #RAR-raden i filen."
    case "not_calendar_year_end" | "not_calendar_year_start":
      message = (
        f"{file_year} är inte ett kalenderår: en enskild firma har räkenskapsår till 31 december, och bara det första får börja efter 1 januari "
        + "(BFL 3 kap.). Kontrollera #RAR-raden i filen."
      )
    case "start_not_first_of_month":
      message = (
        f"SIE-filens räkenskapsår börjar {start}: endast företagets kronologiskt första räkenskapsår får börja mitt i månaden. "
        + "Efterföljande räkenskapsår måste börja den 1:a i en månad (BFL 3 kap.). Kontrollera datumen i #RAR-raden."
      )
    case "end_not_month_end":
      message = f"SIE-filens räkenskapsår slutar {end}: räkenskapsår måste sluta på månadens sista dag (BFL 3 kap.). Kontrollera datumen i #RAR-raden."
    case "exceeds_18_months":
      message = (
        f"{file_year} omfattar {issue.months} månader: ett räkenskapsår får vara högst 18 månader (BFL 3 kap.). "
        + "Kontrollera #RAR-raden i filen och exportera om från källsystemet med ett räkenskapsår per fil."
      )
  return {"verdict": "invalid", "message": message}


async def ensure_sie_fiscal_period(session: AsyncSession, company_id: UUID | str, start_date: str, end_date: str) -> str:
  """ensureFiscalPeriod: the id of the year the import books in, created when the verdict says so. A conflict or an illegal
  year raises before anything is written."""
  precheck = await precheck_fiscal_period(session, company_id, start_date, end_date)
  if precheck["verdict"] == "match":
    return precheck["periodId"]
  if precheck["verdict"] in ("conflict", "invalid"):
    raise user_facing(SIEFiscalYearError(precheck["message"]))
  if precheck["replacesEmptyPeriodId"]:
    await _delete_empty_period(session, company_id, precheck["replacesEmptyPeriodId"], start_date, end_date)

  # Linked only to the year that ends the day before: year-end carries balances along previous_period_id, and a link across
  # missing years once sent a company's opening balance two years forward.
  from api.bookkeeping.period_service import resolve_previous_fiscal_period  # which imports this module through api.sie.service

  predecessor = await resolve_previous_fiscal_period(session, company_id, {"period_start": start_date})
  created = await attempt(
    session,
    "INSERT INTO fiscal_periods (company_id, name, period_start, period_end, is_closed, opening_balances_set, previous_period_id) "
    + "VALUES (:c, :n, CAST(CAST(:s AS text) AS date), CAST(CAST(:e AS text) AS date), false, false, CAST(CAST(:p AS text) AS uuid)) RETURNING id",
    {"c": company_id, "n": fiscal_year_name(start_date, end_date), "s": start_date, "e": end_date, "p": predecessor["id"] if predecessor else None},
  )
  # exclusion_violation: a year the verdict did not weigh (it judges the latest overlapping one), or one created since.
  if sqlstate(created.error) == "23P01":
    log.warning("the fiscal year of an SIE file overlaps another year", company_id=str(company_id), error=db_message(created.error))
    raise user_facing(
      SIEFiscalYearError(
        f"SIE-filens räkenskapsår ({start_date} till {end_date}) överlappar ett annat räkenskapsår i Fortknox och kunde inte läggas upp. "
        + "Importera filen på nytt, så prövas den mot räkenskapsåren som de ser ut nu."
      )
    )
  if created.error is not None:
    raise created.error
  period_id = created.rows[0]["id"]

  # The year after it, imported earlier, now follows this one. A failure leaves the link empty, which every reader handles.
  await attempt(
    session,
    "UPDATE fiscal_periods SET previous_period_id = :p WHERE company_id = :c AND period_start = CAST(CAST(:next AS text) AS date)",
    {"p": period_id, "c": company_id, "next": add_days_iso(end_date, 1)},
  )
  return str(period_id)


async def _delete_empty_period(session: AsyncSession, company_id: UUID | str, period_id: str, start: str, end: str) -> None:
  """The links to the empty year go first, since previous_period_id has no ON DELETE action. One left cleared by a later
  failure does no harm: every reader falls back to the year ending the day before."""
  target = {"c": company_id, "p": period_id}
  unlinked = await attempt(
    session, "UPDATE fiscal_periods SET previous_period_id = NULL WHERE company_id = :c AND previous_period_id = CAST(CAST(:p AS text) AS uuid)", target
  )
  if unlinked.error is not None:
    raise unlinked.error
  deleted = await attempt(session, "DELETE FROM fiscal_periods WHERE id = CAST(CAST(:p AS text) AS uuid) AND company_id = :c", target)
  # foreign_key_violation: another table holds rows for the year.
  if sqlstate(deleted.error) == "23503":
    log.warning(
      "the empty fiscal year an SIE import overlaps is still referenced", company_id=str(company_id), period_id=period_id, error=db_message(deleted.error)
    )
    raise user_facing(
      SIEFiscalYearError(
        f"Räkenskapsåret som överlappar SIE-filens räkenskapsår ({start} till {end}) är tomt men kan inte ersättas, "
        + "eftersom andra uppgifter är kopplade till det. Ändra dess datum under Inställningar > Bokföring > Räkenskapsår "
        + f"till {start} till {end}, så används det för importen, eller så att det inte längre överlappar. "
        + "Importera sedan filen på nytt."
      )
    )
  if deleted.error is not None:
    raise deleted.error
