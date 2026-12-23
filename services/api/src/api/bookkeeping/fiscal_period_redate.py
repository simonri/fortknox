"""redate_fiscal_period (python_service, the f55bc8614 pin's definition): move a räkenskapsår's dates, or answer whether
it can move (dry run), with the blockers that stop it, each a Swedish sentence. Ported by bookkeeping.delta.26 with
src/lib/core/bookkeeping/fiscal-year-service.ts, its caller.

Everything the year holds is checked under the year's row lock in the transaction that moves the dates, so nothing can
land in between: the year's own state, the BFL 3 kap. shape, the neighbours (BFNAR 2013:2), verifikat and drafts,
budget months, posted opening balances, the company lock date, year-end work and filings.
"""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.js_dates import last_day_of_month
from api.common.dates import add_days_iso

ANNUAL_FILING_TYPES = (
  "moms_yearly",
  "inkomstdeklaration_ab",
  "inkomstdeklaration_ef",
  "inkomstdeklaration_ekonomisk_forening",
  "inkomstdeklaration_ideell_forening",
  "arsredovisning",
  "arsredovisning_ekonomisk_forening",
)

_OTHERS = "FROM fiscal_periods o WHERE o.company_id = CAST(:c AS uuid) AND o.id <> CAST(:id AS uuid)"
_ENTRIES = "FROM journal_entries e WHERE e.company_id = CAST(:c AS uuid) AND e.fiscal_period_id = CAST(:id AS uuid)"
_VOUCHER = "format('%s%s (%s)', e.voucher_series, e.voucher_number, to_char(e.entry_date, 'YYYY-MM-DD'))"
_VOUCHER_ORDER = "e.entry_date, e.voucher_series, e.voucher_number"


def blocker(code: str, message_sv: str, **facts: Any) -> dict[str, Any]:
  return {"code": code, "message_sv": message_sv, **facts}


async def _row(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  return (await session.execute(text(sql), params)).mappings().first()


async def _exists(session: AsyncSession, sql: str, params: dict[str, Any]) -> bool:
  return bool((await session.execute(text(f"SELECT EXISTS (SELECT 1 {sql})"), params)).scalar_one())


async def _shape_blockers(session: AsyncSession, params: dict[str, Any], start: date, end: date) -> list[dict[str, Any]]:
  """2. The BFL 3 kap. shape of the new year."""
  blockers: list[dict[str, Any]] = []
  entity_type = (await session.execute(text("SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)"), params)).scalar_one_or_none()
  is_first = not await _exists(session, f"{_OTHERS} AND o.period_start < :start", params)

  if end.day != last_day_of_month(end.year, end.month):
    blockers.append(blocker("end_not_month_end", "Räkenskapsåret måste sluta på sista dagen i en månad (BFL 3 kap.).", period_end=end.isoformat()))
  if not is_first and start.day != 1:
    blockers.append(
      blocker(
        "start_not_first_of_month",
        "Räkenskapsåret måste börja den 1:a i en månad. Bara företagets första räkenskapsår får börja mitt i en månad (BFL 3 kap. 1 och 3 §§).",
        period_start=start.isoformat(),
      )
    )
  # Same count as months_between(): a mid-month start counts its month in full.
  months = (end.year - start.year) * 12 + (end.month - start.month) + 1
  if months > 18:
    blockers.append(
      blocker(
        "exceeds_18_months",
        f"Räkenskapsåret blir {months} månader. Ett räkenskapsår får vara högst 18 månader (BFL 3 kap.).",
        months=months,
        max_months=18,
      )
    )
  if entity_type == "enskild_firma":
    if (end.month, end.day) != (12, 31):
      blockers.append(blocker("enskild_firma_calendar_year", "Enskild firma måste ha slutdatum 31 december enligt BFL 3 kap.", period_end=end.isoformat()))
    elif not is_first and (start.month, start.day) != (1, 1):
      blockers.append(
        blocker(
          "enskild_firma_calendar_year",
          "Enskild firma måste använda kalenderår (1 januari till 31 december) enligt BFL 3 kap.",
          period_start=start.isoformat(),
        )
      )
  return blockers


async def _neighbour_blockers(session: AsyncSession, params: dict[str, Any], start: date, end: date) -> list[dict[str, Any]]:
  """3. Neighbours: never overlap, stay contiguous (BFNAR 2013:2)."""
  other = await _row(session, f"SELECT o.id, o.name {_OTHERS} AND o.period_start <= :end AND o.period_end >= :start ORDER BY o.period_start LIMIT 1", params)
  if other is not None:
    return [
      blocker(
        "overlap",
        f"De nya datumen överlappar {other['name']}.",
        overlapping_period_id=str(other["id"]),
        overlapping_period_name=other["name"],
      )
    ]
  blockers: list[dict[str, Any]] = []
  before = await _row(session, f"SELECT o.id, o.name, o.period_end {_OTHERS} AND o.period_end < :start ORDER BY o.period_end DESC LIMIT 1", params)
  if before is not None:
    expected = add_days_iso(before["period_end"].isoformat(), 1)
    if start.isoformat() != expected:
      blockers.append(
        blocker(
          "not_contiguous",
          f"Räkenskapsåret måste börja {expected}, dagen efter att {before['name']} slutar.",
          expected_start=expected,
          preceding_period_id=str(before["id"]),
        )
      )
  after = await _row(session, f"SELECT o.id, o.name, o.period_start {_OTHERS} AND o.period_start > :end ORDER BY o.period_start LIMIT 1", params)
  if after is not None:
    expected = add_days_iso(after["period_start"].isoformat(), -1)
    if end.isoformat() != expected:
      blockers.append(
        blocker(
          "not_contiguous",
          f"Räkenskapsåret måste sluta {expected}, dagen innan {after['name']} börjar.",
          expected_end=expected,
          following_period_id=str(after["id"]),
        )
      )
  return blockers


async def _content_blockers(session: AsyncSession, params: dict[str, Any], *, start_moves: bool) -> list[dict[str, Any]]:
  """4-5. Verifikat, drafts, budget months and posted opening balances."""
  blockers: list[dict[str, Any]] = []

  # Numbered verifikat (posted, reversed, or a cancelled orphan that kept its number) and drafts are counted apart: a
  # draft can be re-dated or deleted, a verifikat only corrected.
  outside = await _row(
    session,
    f"""
      SELECT count(*) AS count, min(e.entry_date) AS first_date, max(e.entry_date) AS last_date,
             string_agg({_VOUCHER}, ', ' ORDER BY {_VOUCHER_ORDER}) FILTER (WHERE e.rn <= 5) AS examples
        FROM (SELECT e.entry_date, e.voucher_series, e.voucher_number, row_number() OVER (ORDER BY {_VOUCHER_ORDER}) AS rn
              {_ENTRIES}
                AND (e.status IN ('posted', 'reversed') OR (e.status = 'cancelled' AND COALESCE(e.voucher_number, 0) > 0))
                AND (e.entry_date < :start OR e.entry_date > :end)) e
    """,
    params,
  )
  count = outside["count"]
  if count > 0:
    blockers.append(
      blocker(
        "entries_outside",
        f"En bokförd verifikation ligger utanför de nya datumen: {outside['examples']}."
        if count == 1
        else f"{count} bokförda verifikationer ligger utanför de nya datumen: {outside['examples']}{' med flera' if count > 5 else ''}.",
        count=count,
        first_date=outside["first_date"].isoformat(),
        last_date=outside["last_date"].isoformat(),
      )
    )

  count = (
    await session.execute(text(f"SELECT count(*) {_ENTRIES} AND e.status = 'draft' AND (e.entry_date < :start OR e.entry_date > :end)"), params)
  ).scalar_one()
  if count > 0:
    blockers.append(
      blocker(
        "drafts_outside",
        "Ett utkast ligger utanför de nya datumen. Ändra dess datum eller ta bort det först."
        if count == 1
        else f"{count} utkast ligger utanför de nya datumen. Ändra deras datum eller ta bort dem först.",
        count=count,
      )
    )

  count = (
    await session.execute(
      text("""
        SELECT count(*) FROM journal_entries e
         WHERE e.company_id = CAST(:c AS uuid) AND e.fiscal_period_id <> CAST(:id AS uuid)
           AND e.status <> 'cancelled' AND e.entry_date BETWEEN :start AND :end
      """),
      params,
    )
  ).scalar_one()
  if count > 0:
    blockers.append(
      blocker(
        "other_year_entries",
        "En verifikation i ett annat räkenskapsår ligger inom de nya datumen."
        if count == 1
        else f"{count} verifikationer i ett annat räkenskapsår ligger inom de nya datumen.",
        count=count,
      )
    )

  # Every budget month stays inside the year, the start month in full (accounted#134).
  budgets = await _row(
    session,
    """
      SELECT count(DISTINCT b.id) AS count, string_agg(DISTINCT format('"%s"', b.name), ', ') AS names
        FROM budgets b JOIN budget_lines bl ON bl.budget_id = b.id
       WHERE b.company_id = CAST(:c AS uuid) AND b.fiscal_period_id = CAST(:id AS uuid)
         AND (bl.month < :start_month OR bl.month > :end)
    """,
    params,
  )
  if budgets["count"] > 0:
    blockers.append(
      blocker(
        "budget_months_outside",
        f"Budgeten {budgets['names']} har belopp för månader utanför de nya datumen. Ta bort de månaderna ur budgeten först."
        if budgets["count"] == 1
        else f"Budgetarna {budgets['names']} har belopp för månader utanför de nya datumen. Ta bort de månaderna ur budgetarna först.",
        count=budgets["count"],
      )
    )

  # Opening balances open the year on its first day: the start cannot move away from posted ones.
  if start_moves:
    opening = await _row(
      session,
      f"""
        SELECT count(*) AS count, string_agg({_VOUCHER}, ', ' ORDER BY {_VOUCHER_ORDER}) AS examples
        {_ENTRIES} AND e.status = 'posted' AND (e.source_type = 'opening_balance' OR e.id = CAST(:ib AS uuid))
      """,
      params,
    )
    if opening["count"] > 0:
      blockers.append(
        blocker(
          "opening_balance",
          f"Räkenskapsåret har bokförda ingående balanser ({opening['examples']}). Startdatumet kan inte flyttas så länge de finns.",
          count=opening["count"],
        )
      )
  return blockers


async def _year_end_blockers(session: AsyncSession, params: dict[str, Any], period: Any, *, start_fix: bool) -> list[dict[str, Any]]:
  """7. Year-end work computed on the current dates. The first-year start correction leaves the closing verifikat
  valid; the year-end work that reads the start keeps blocking."""
  blockers: list[dict[str, Any]] = []
  if not start_fix and await _exists(session, f"{_ENTRIES} AND e.source_type = 'year_end' AND e.status = 'posted'", params):
    blockers.append(blocker("year_end_entries", "Räkenskapsåret har ett bokfört bokslut. Återför bokslutet först."))
  posted_for = "JOIN journal_entries e ON e.id = x.journal_entry_id WHERE x.company_id = CAST(:c AS uuid) AND x.fiscal_period_id = CAST(:id AS uuid)"
  if await _exists(session, f"FROM kontantmetod_cutoff_entries x {posted_for} AND e.status = 'posted'", params):
    blockers.append(blocker("kontantmetod_cutoff", "Bokslutsposter för kontantmetoden är bokförda för räkenskapsåret. Återför dem först."))
  if await _exists(session, f"FROM depreciation_schedules x {posted_for} AND e.status = 'posted'", params):
    blockers.append(blocker("depreciation_posted", "Årets avskrivningar är bokförda och beräknade på de nuvarande datumen. Återför dem först."))
  if period["tax_depreciation_method"] is not None:
    blockers.append(blocker("tax_depreciation", "En skattemässig avskrivning är vald för räkenskapsåret och beräknad på de nuvarande datumen."))
  return blockers


async def _filing_blockers(session: AsyncSession, params: dict[str, Any], period_end: date) -> list[dict[str, Any]]:
  """8. Filings that state the year's dates."""
  blockers: list[dict[str, Any]] = []
  of_year = "x.company_id = CAST(:c AS uuid) AND x.fiscal_period_id = CAST(:id AS uuid)"
  if (
    await _exists(session, f"FROM annual_report_versions x WHERE {of_year} AND x.status IN ('ready_for_signature', 'signed', 'filed', 'registered')", params)
    or await _exists(session, f"FROM arsredovisning_signature_requests x WHERE {of_year} AND x.status = 'signed'", params)
    or await _exists(session, f"FROM arsredovisning_submissions x WHERE {of_year} AND x.status NOT IN ('draft', 'kontrollerad', 'error')", params)
  ):
    blockers.append(blocker("annual_report", "Årsredovisningen för räkenskapsåret är färdigställd, signerad eller inskickad med de nuvarande datumen."))
  if await _exists(session, f"FROM tax_assessment_notices x WHERE {of_year}", params):
    blockers.append(blocker("tax_assessment", "Ett beslut om slutlig skatt är registrerat för räkenskapsåret."))

  # Annual deadlines carry the year's label (getFiscalYearLabel): "2026", or "2025/2026" for a broken year. A filed one
  # (submitted by hand or confirmed at Skatteverket) was declared on the current dates.
  label = str(period_end.year) if period_end.month == 12 else f"{period_end.year - 1}/{period_end.year}"
  filed = (
    await session.execute(
      text("""
        SELECT string_agg(DISTINCT CASE
                 WHEN d.tax_deadline_type = 'moms_yearly' THEN 'momsdeklaration för helår'
                 WHEN d.tax_deadline_type LIKE 'inkomstdeklaration%' THEN 'inkomstdeklaration'
                 ELSE 'årsredovisning'
               END, ', ')
          FROM deadlines d
         WHERE d.company_id = CAST(:c AS uuid) AND d.tax_period = :label
           AND d.status IN ('submitted', 'confirmed') AND d.tax_deadline_type = ANY(:types)
      """),
      {**params, "label": label, "types": list(ANNUAL_FILING_TYPES)},
    )
  ).scalar_one()
  if filed is not None:
    blockers.append(blocker("annual_filing", f"Följande är redan inlämnat för räkenskapsåret: {filed}.", tax_period=label))
  return blockers


async def redate_fiscal_period(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: UUID | str,
  period_start: date | None,
  period_end: date | None,
  name: str | None = None,
  dry_run: bool = False,
  user_id: UUID | str | None = None,
) -> dict[str, Any]:
  """`{ok: true, changed, dry_run, period, ...}`, or `{ok: false, code}` with FORBIDDEN, PERIOD_NOT_FOUND or
  FISCAL_PERIOD_DATES_BLOCKED and its blockers `[{code, message_sv, ...}]`."""
  params: dict[str, Any] = {"c": str(company_id), "id": str(period_id)}
  role = None
  if user_id is not None:
    role = (
      await session.execute(
        text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {**params, "u": str(user_id)}
      )
    ).scalar_one_or_none()
  if role is None or role == "viewer":
    return {"ok": False, "code": "FORBIDDEN"}

  # FOR UPDATE conflicts with the FOR KEY SHARE lock a journal_entries insert takes on its period, so no verifikat lands
  # in the year between the checks and the UPDATE. A dry run only reads.
  period = await _row(
    session,
    "SELECT fp.*, to_jsonb(fp) AS row_json FROM fiscal_periods fp WHERE fp.id = CAST(:id AS uuid) AND fp.company_id = CAST(:c AS uuid)"
    + ("" if dry_run else " FOR UPDATE"),
    params,
  )
  if period is None:
    return {"ok": False, "code": "PERIOD_NOT_FOUND"}

  old_start, old_end = period["period_start"], period["period_end"]
  start = period_start if period_start is not None else old_start
  end = period_end if period_end is not None else old_end
  new_name = (name or "").strip(" ") or period["name"]
  start_moves, end_moves = start != old_start, end != old_end
  dates_move = start_moves or end_moves
  params |= {"start": start, "end": end, "start_month": start.replace(day=1), "ib": period["opening_balance_entry_id"]}

  # The first-year start correction (crm#1140): only the start of the company's earliest year moves, within the calendar
  # month it already starts in, and the name stays. It reassigns nothing booked and every amount the bokslut computed in
  # whole months stays the same, so the year's own close and lock, its closing verifikat and the company lock date do
  # not block it. What depends on the exact start (opening balances, planned depreciation, the kontantmetod cut-off, a
  # tax depreciation election, a finalized annual report, filings) still does.
  start_fix = (
    start_moves
    and not end_moves
    and new_name == period["name"]
    and (start.year, start.month) == (old_start.year, old_start.month)
    and not await _exists(session, f"{_OTHERS} AND o.period_start < :first", {**params, "first": min(start, old_start)})
  )

  # 1. The year's own state.
  blockers: list[dict[str, Any]] = []
  if not start_fix and (period["is_closed"] or period["closed_externally"] or period["closing_entry_id"] is not None):
    blockers.append(blocker("period_closed", "Räkenskapsåret är stängt."))
  if not start_fix and period["locked_at"] is not None:
    blockers.append(blocker("period_locked", "Räkenskapsåret är låst. Lås upp det först om datumen behöver rättas."))
  if period["import_hold"] is not None:
    blockers.append(blocker("sie_import_hold", "En SIE-import pågår i räkenskapsåret. Slutför eller ångra importen först."))
  if period["opening_balance_review_import_id"] is not None:
    blockers.append(blocker("opening_balance_review", "Ingående balanser från en SIE-import väntar på granskning. Granska dem först."))

  if dates_move and end <= start:
    blockers.append(blocker("end_not_after_start", "Slutdatumet måste ligga efter startdatumet.", period_start=start.isoformat(), period_end=end.isoformat()))
  elif dates_move:
    blockers += await _shape_blockers(session, params, start, end)
    blockers += await _neighbour_blockers(session, params, start, end)
    blockers += await _content_blockers(session, params, start_moves=start_moves)

    # 6. The company lock date may not reach any day that changes hands.
    lock_through = (
      await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)"), params)
    ).scalar_one_or_none()
    reaches = lock_through is not None and (lock_through >= min(start, old_start) if start_moves else lock_through > min(end, old_end))
    if not start_fix and reaches:
      day = lock_through.isoformat()
      blockers.append(
        blocker(
          "company_lock_date",
          f"Bokföringen är låst t.o.m. {day} och ändringen rör dagar i den låsta delen. Flytta låsdatumet först.",
          locked_through=day,
        )
      )

    blockers += await _year_end_blockers(session, params, period, start_fix=start_fix)
    blockers += await _filing_blockers(session, params, old_end)

  if blockers:
    return {
      "ok": False,
      "code": "FISCAL_PERIOD_DATES_BLOCKED",
      "blockers": blockers,
      "period": {"id": str(period["id"]), "name": period["name"], "period_start": old_start.isoformat(), "period_end": old_end.isoformat()},
      "requested": {"period_start": start.isoformat(), "period_end": end.isoformat()},
    }
  if not dates_move and new_name == period["name"]:
    return {"ok": True, "changed": False, "dry_run": dry_run, "period": period["row_json"]}
  if dry_run:
    return {
      "ok": True,
      "changed": True,
      "dry_run": True,
      "period": period["row_json"],
      "requested": {"name": new_name, "period_start": start.isoformat(), "period_end": end.isoformat()},
    }

  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("""
            UPDATE fiscal_periods SET period_start = :start, period_end = :end, name = :name
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) RETURNING to_jsonb(fiscal_periods)
          """),
          {**params, "name": new_name},
        )
      ).scalar_one()
  except DBAPIError as e:
    if getattr(e.orig, "sqlstate", None) != "23P01":
      raise
    # A concurrent create won the race past the overlap read above.
    return {
      "ok": False,
      "code": "FISCAL_PERIOD_DATES_BLOCKED",
      "blockers": [blocker("overlap", "De nya datumen överlappar ett annat räkenskapsår.")],
    }
  return {
    "ok": True,
    "changed": True,
    "dry_run": False,
    "period": updated,
    "previous": {"name": period["name"], "period_start": old_start.isoformat(), "period_end": old_end.isoformat()},
  }
