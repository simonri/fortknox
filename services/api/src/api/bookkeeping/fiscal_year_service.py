"""Räkenskapsår (fiscal years) as operations: create, edit, unlock, and the klarmarkera pair (port of
lib/core/bookkeeping/fiscal-year-service.ts, ported early by bookkeeping.api.01; at f55bc8614 since bookkeeping.delta.26).

One implementation behind the dashboard routes (/bookkeeping/fiscal-periods), the v1 operations and their MCP tools,
answering an OperationOutcome with registry codes so every door says the same thing. unlock / close-external /
reopen-external run period_service's own transitions (their audit_log rows and events stay as they are) and only
translate the refusals, by the codes they carry, into failures.

The rules (BFL 3 kap. for the shape of a year, BFNAR 2013:2 for the continuity chain):
  - a year is at most 18 months, ends on a month end, and starts on the 1st unless it is the company's earliest year;
  - years are contiguous: a new year chains onto its predecessor and, when it fills a gap, ends the day before its
    successor, unless the gap is longer than one year may be, which is filled one legal year at a time from its oldest
    end; a year prepended before the earliest ends the day before it; years never overlap (409);
  - a closed or locked year is never edited, except the first-year start correction (_closed_year_refusal), and an open
    year's dates move only while nothing it holds would fall outside them (redate_fiscal_period);
  - an enskild firma uses the calendar year (BFL 3 kap.);
  - an open prior year is information, never a gate (the PRIOR_FISCAL_YEAR_STILL_OPEN warning).

A dry run reads and writes nothing: it is the MCP staging preview.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import fiscal_period_redate, period_service
from api.bookkeeping.fiscal_period_redate import ANNUAL_FILING_TYPES, blocker
from api.bookkeeping.js_dates import last_day_of_month
from api.bookkeeping.rows import pg_error_message, pg_row, pg_value
from api.bookkeeping.validate_period_duration import (
  PeriodDurationIssue,
  check_period_duration,
  exceeds_fiscal_year_cap,
  is_first_fiscal_period,
  parse_date_parts,
)
from api.common.dates import add_days_iso
from api.common.js_error import error_message
from api.common.structured_errors import has_error_entry
from api.common.user_facing import user_facing_code
from api.companies.entity_type import fiscal_year_locked_to_calendar, resolve_company_entity_type
from api.logging import Logger


@dataclass(frozen=True, slots=True)
class OperationContext:
  """lib/operations/types.ts OperationContext: the caller's session, company, user and logger."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Logger


@dataclass(frozen=True, slots=True)
class OperationOutcome:
  """lib/operations/types.ts OperationOutcome: ok with `data` (or a dry-run `preview`) and optional `warnings`, or a
  failure carrying either a thrown `error` or a registry `code` with `details` and an optional message in Swedish and
  English."""

  ok: bool
  data: Any = None
  dry_run: bool = False
  preview: Any = None
  created: bool | None = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  code: str | None = None
  details: Any = None
  error: BaseException | None = None
  message_sv: str | None = None
  # What a failure left posted (partialPostedIds), by the name of the detail that carries it.
  partial_posted_ids: dict[str, str] | None = None
  # With message_sv: the English sentence and the hint of a refusal that names what the registry cannot.
  message_en: str | None = None
  remediation: Any = None


def _failure(code: str, details: Any = None, message_sv: str | None = None, error: BaseException | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv, error=error)


def _duration_failure(issue: PeriodDurationIssue, start: str, end: str) -> OperationOutcome:
  """The code, details and Swedish sentence for a broken BFL 3 kap. shape rule."""
  match issue.rule:
    case "end_not_after_start":
      return _failure("FISCAL_PERIOD_INVALID_DATES", {"rule": issue.rule, "period_start": start, "period_end": end})
    case "start_not_first_of_month":
      return _failure("FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH", {"period_start": start})
    case "end_not_month_end":
      return _failure("FISCAL_PERIOD_END_NOT_MONTH_END", {"period_end": end})
    case "not_calendar_year_end":
      return _failure(
        "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR",
        {"rule": "end_31_december", "period_end": end},
        "Enskild firma måste ha slutdatum 31 december enligt BFL 3 kap.",
      )
    case "not_calendar_year_start":
      return _failure(
        "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR",
        {"rule": "start_1_january", "period_start": start},
        "Enskild firma måste använda kalenderår (1 januari till 31 december) enligt BFL 3 kap.",
      )
    case "exceeds_18_months":
      return _failure(
        "FISCAL_PERIOD_TOO_LONG",
        {"months": issue.months, "max_months": 18},
        f"Räkenskapsåret är {issue.months} månader. Ett räkenskapsår får vara högst 18 månader (BFL 3 kap.).",
      )


def _overlap_failure(overlapping: dict[str, Any]) -> OperationOutcome:
  return _failure(
    "FISCAL_PERIOD_OVERLAP",
    {"overlapping_period_id": overlapping["id"], "overlapping_period_name": overlapping["name"]},
    f"Räkenskapsåret överlappar {overlapping['name']}.",
  )


async def _overlapping(session: AsyncSession, company_id: UUID, start: str, end: str, exclude_id: str | None = None) -> dict[str, Any] | None:
  rows = (
    (
      await session.execute(
        text(
          "SELECT id, name FROM fiscal_periods WHERE company_id = :c"
          + (" AND id <> CAST(:x AS text)::uuid" if exclude_id is not None else "")
          + " AND period_start <= CAST(:e AS text)::date AND period_end >= CAST(:s AS text)::date LIMIT 1"
        ),
        {"c": company_id, "s": start, "e": end, **({"x": exclude_id} if exclude_id is not None else {})},
      )
    )
    .mappings()
    .all()
  )
  return pg_row(rows[0]) if rows else None


@dataclass(frozen=True, slots=True)
class _WideGap:
  """A hole between two recorded years that is longer than a räkenskapsår may be."""

  # Its first day: where the next fill year starts.
  start: str
  # Its last day: the day before the following year starts.
  end: str
  following_period_id: str


def _wide_gap_after(sorted_periods: Sequence[dict[str, Any]], predecessor: dict[str, Any] | None) -> _WideGap | None:
  """The hole after `predecessor` when no single legal year can close it (BFL 3 kap.), else None. An SIE import that
  adds an old year to a company with a later one leaves such a hole, filled one year at a time from its oldest end, as
  the bank door fills it (missing_fiscal_years)."""
  if predecessor is None:
    return None
  following = next((p for p in sorted_periods if p["period_start"] > predecessor["period_end"]), None)
  if following is None:
    return None
  start = add_days_iso(predecessor["period_end"], 1)
  end = add_days_iso(following["period_start"], -1)
  return _WideGap(start, end, following["id"]) if exceeds_fiscal_year_cap(start, end) else None


def _with_stepwise_fill(failure: OperationOutcome, gap: _WideGap) -> OperationOutcome:
  """A refusal inside a wide gap, with the way forward: the date the next fill year starts on, and that the gap takes
  one legal year at a time."""
  way_forward = (
    "Luckan fram till nästa räkenskapsår är längre än 18 månader och fylls ett räkenskapsår i taget: "
    + f"skapa först ett år som börjar {gap.start} (normalt 12 månader), sedan nästa, tills det sista slutar {gap.end}."
  )
  return replace(
    failure,
    details={**(failure.details or {}), "expected_start": gap.start, "gap_end": gap.end, "following_period_id": gap.following_period_id},
    message_sv=" ".join(part for part in (failure.message_sv, way_forward) if part),
  )


async def create_fiscal_period(ctx: OperationContext, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create a räkenskapsår (`input_`: name, period_start, period_end)."""
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log
  name, start, end = input_["name"], input_["period_start"], input_["period_end"]

  # Every existing period, oldest first, to place the new one.
  try:
    async with session.begin_nested():
      sorted_periods = [
        pg_row(r)
        for r in (
          await session.execute(
            text("SELECT id, period_start, period_end, is_closed FROM fiscal_periods WHERE company_id = :c ORDER BY period_start ASC"), {"c": company_id}
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    log.error("fiscal period list failed", error=repr(e))
    return _failure("UNKNOWN_ERROR", error=e)

  # A mid-month start is legal for the company's first year only (BFL 3 kap. 1 and 3 §§), also when that year is
  # backfilled before the ones already recorded.
  is_first_period = is_first_fiscal_period(start, [p["period_start"] for p in sorted_periods])
  entity_type = await resolve_company_entity_type(session, company_id)

  # The new period's immediate neighbours (periods never overlap, so period_start order is period_end order).
  predecessor = next((p for p in reversed(sorted_periods) if p["period_end"] < start), None)
  successor = next((p for p in sorted_periods if p["period_start"] > end), None)
  wide_gap = _wide_gap_after(sorted_periods, predecessor)
  # Whether the new period ends the day before its successor starts, so the successor follows it directly.
  successor_expected_end = add_days_iso(successor["period_start"], -1) if successor is not None else None
  reaches_successor = successor_expected_end is not None and end == successor_expected_end

  duration_issue = check_period_duration(start, end, is_first_period=is_first_period, calendar_year_only=fiscal_year_locked_to_calendar(entity_type))
  if duration_issue is not None:
    failure = _duration_failure(duration_issue, start, end)
    # One year asked to close a gap longer than a year may be: the cap holds, and the refusal says how the gap is filled.
    return _with_stepwise_fill(failure, wide_gap) if duration_issue.rule == "exceeds_18_months" and wide_gap is not None else failure

  open_prior_periods: list[dict[str, Any]] = []

  if sorted_periods:
    earliest = sorted_periods[0]
    latest = sorted_periods[-1]
    is_prepend = end < earliest["period_start"]
    is_append = start > latest["period_end"]

    if is_prepend:
      # Prepend before the earliest period: it ends the day before the earliest one starts.
      expected_end = add_days_iso(earliest["period_start"], -1)
      if end != expected_end:
        return _failure(
          "FISCAL_PERIOD_NOT_CONTIGUOUS",
          {"expected_end": expected_end, "following_period_id": earliest["id"]},
          f"Räkenskapsåret måste sluta {expected_end}, dagen innan det tidigaste räkenskapsåret börjar.",
        )
    else:
      # Append or gap fill: chain onto the immediate predecessor.
      if predecessor is not None:
        expected_start = add_days_iso(predecessor["period_end"], 1)
        if start != expected_start:
          failure = _failure(
            "FISCAL_PERIOD_NOT_CONTIGUOUS",
            {"expected_start": expected_start, "preceding_period_id": predecessor["id"]},
            f"Räkenskapsåret måste börja {expected_start}, dagen efter att föregående räkenskapsår slutar.",
          )
          return _with_stepwise_fill(failure, wide_gap) if wide_gap is not None else failure
      # Gap fill: also end the day before the successor, so the hole is filled completely. Not in a hole longer than a
      # year may be (crm#1982): there that rule and the 18 month cap exclude each other, so the year chains onto its
      # predecessor and the rest of the hole waits for the next create.
      if successor is not None and not reaches_successor and wide_gap is None:
        return _failure(
          "FISCAL_PERIOD_NOT_CONTIGUOUS",
          {"expected_end": successor_expected_end, "following_period_id": successor["id"]},
          f"Räkenskapsåret måste sluta {successor_expected_end}, dagen innan nästa räkenskapsår börjar.",
        )

      # An open prior räkenskapsår is INFORMATION, never a gate (BFL 5 kap 2 § and 6 kap bind at once). A period
      # counts as effectively locked when its locked_at is set or bookkeeping_locked_through covers its end.
      if is_append:
        open_periods: list[dict[str, Any]] = []
        lock_through: str | None = None
        try:
          async with session.begin_nested():
            open_periods = [
              pg_row(r)
              for r in (
                await session.execute(
                  text(
                    "SELECT id, name, period_start, period_end FROM fiscal_periods"
                    + " WHERE company_id = :c AND is_closed = false AND locked_at IS NULL ORDER BY period_start ASC"
                  ),
                  {"c": company_id},
                )
              )
              .mappings()
              .all()
            ]
        except DBAPIError:
          open_periods = []
        try:
          async with session.begin_nested():
            settings_rows = (
              await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})
            ).all()
          lock_through = pg_value(settings_rows[0][0]) if len(settings_rows) == 1 else None
        except DBAPIError:
          lock_through = None
        open_prior_periods = [p for p in open_periods if not (lock_through and p["period_end"] <= lock_through)]

  # Defense in depth beside the DB exclusion constraint.
  try:
    async with session.begin_nested():
      overlapping = await _overlapping(session, company_id, start, end)
  except DBAPIError:
    overlapping = None
  if overlapping is not None:
    return _overlap_failure(overlapping)

  previous_period_id = predecessor["id"] if predecessor is not None else None
  # The period that follows the new one directly. Append has none, and neither has a fill year that leaves the rest of a
  # wide gap open: previous_period_id means the year ending the day before, so the successor keeps its link until the
  # year that reaches it is created.
  period_to_relink = successor if reaches_successor else None

  warnings: list[dict[str, str]] = []
  if open_prior_periods:
    names = ", ".join(p["name"] for p in open_prior_periods)
    warnings.append(
      {
        "code": "PRIOR_FISCAL_YEAR_STILL_OPEN",
        "message_sv": (
          f"Räkenskapsåret är skapat och du kan bokföra i det direkt. {names} är fortfarande öppet, "
          + "vilket är normalt medan bokslutet pågår: du får bokföra i båda åren samtidigt. "
          + "Ingående balanser bokförs automatiskt när bokslutet för föregående år körs."
        ),
        "message_en": (
          f"The fiscal year was created and is bookable now. {names} is still open, which is normal while its "
          + "year-end is in progress: both years can be booked at once. Opening balances are posted automatically when the prior year-end runs."
        ),
      }
    )

  if dry_run:
    preview: dict[str, Any] = {
      "name": name,
      "period_start": start,
      "period_end": end,
      "previous_period_id": previous_period_id,
      "relinks_period_id": period_to_relink["id"] if period_to_relink is not None else None,
      "is_first_period": is_first_period,
    }
    if warnings:
      preview["warnings"] = warnings
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  try:
    async with session.begin_nested():
      created = (
        (
          await session.execute(
            text("""
              INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end, previous_period_id)
              VALUES (:u, :c, :n, CAST(:s AS text)::date, CAST(:e AS text)::date, CAST(:p AS text)::uuid)
              RETURNING *
            """),
            {"u": user_id, "c": company_id, "n": name, "s": start, "e": end, "p": previous_period_id},
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    # 23P01 = exclusion_violation: a concurrent create won the race past the overlap read above.
    if getattr(e.orig, "sqlstate", None) == "23P01":
      return _failure("FISCAL_PERIOD_OVERLAP", {"period_start": start, "period_end": end})
    log.error("fiscal period create failed", error=repr(e))
    return _failure("FISCAL_PERIOD_CREATE_FAILED", {"reason": pg_error_message(e)})
  created_row = pg_row(created)

  if period_to_relink is not None:
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE fiscal_periods SET previous_period_id = :p WHERE id = CAST(:id AS text)::uuid AND company_id = :c"),
          {"p": created["id"], "id": period_to_relink["id"], "c": company_id},
        )
    except DBAPIError as e:
      # The period WAS created, so the request does not fail, but a broken continuity chain must never be silent.
      log.error(
        "failed to relink continuity chain after period create",
        error=repr(e),
        createdPeriodId=created_row["id"],
        relinkPeriodId=period_to_relink["id"],
      )

  return OperationOutcome(ok=True, data={"fiscal_period": created_row}, created=True, warnings=warnings)


def _closed_year_refusal(period: dict[str, Any], input_: dict[str, Any], new_start: str, new_end: str, *, is_first_period: bool) -> OperationOutcome | None:
  """The refusal for editing a closed or locked räkenskapsår, or None when the request is the first-year start correction
  (crm#1140): only the start of the company's earliest year moves, inside the month it already starts in, and the name
  stays. That is how a first year recorded from the 1st of the registration month is moved to the registration day (an
  aktiebolag is bokföringsskyldigt from its registration, and only the first year may start mid-month, BFL 2 and
  3 kap.) after its bokslut has run. Nothing booked moves and every figure the bokslut computed in whole months stays
  the same; redate_fiscal_period still refuses on whatever depends on the exact start."""
  code = "FISCAL_PERIOD_UPDATE_CLOSED" if period["is_closed"] else "FISCAL_PERIOD_UPDATE_LOCKED"
  start_only = new_start != period["period_start"] and new_end == period["period_end"] and (not input_.get("name") or input_["name"] == period["name"])
  if not start_only or not is_first_period:
    return _failure(code)

  month = period["period_start"][:7]
  if new_start[:7] == month:
    return None

  parts = parse_date_parts(period["period_start"])
  month_start = f"{month}-01"
  month_end = f"{month}-{last_day_of_month(parts.year, parts.month):02d}"
  return _failure(
    code,
    {"rule": "start_correction_same_month", "allowed_from": month_start, "allowed_to": month_end},
    f"Startdatumet för ett stängt räkenskapsår kan bara rättas inom samma månad ({month_start} till {month_end}): "
    + "bokslutet är gjort på årets nuvarande antal månader."
    if period["is_closed"]
    else f"Startdatumet för ett låst räkenskapsår kan bara rättas inom samma månad ({month_start} till {month_end}). "
    + "Lås upp året först om startdatumet ska flyttas till en annan månad.",
  )


async def update_fiscal_period(ctx: OperationContext, fiscal_period_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Rename or re-date an open, unlocked räkenskapsår. The name may change at any time on an open year. New dates must
  keep the BFL 3 kap. shape and the chain to the neighbouring years (checked here first, with the codes every door
  knows), and are then written by redate_fiscal_period, which re-checks all of that under a row lock together with
  everything the year holds and names every blocker in Swedish. A request that changes nothing answers the period as is.

  A closed or locked year is never edited, with one exception: the first-year start correction (_closed_year_refusal),
  which redate_fiscal_period checks again under the row lock."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  period = await period_service.fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    return _failure("PERIOD_NOT_FOUND")

  new_name = input_.get("name")
  new_start: str = input_.get("period_start") or period["period_start"]
  new_end: str = input_.get("period_end") or period["period_end"]
  dates_move = new_start != period["period_start"] or new_end != period["period_end"]

  others: list[dict[str, Any]] = []
  is_first_period = False
  if dates_move:
    others = [
      pg_row(r)
      for r in (
        await session.execute(
          text(
            "SELECT id, period_start, period_end, previous_period_id FROM fiscal_periods"
            + " WHERE company_id = :c AND id <> CAST(:p AS text)::uuid ORDER BY period_start ASC"
          ),
          {"c": company_id, "p": fiscal_period_id},
        )
      )
      .mappings()
      .all()
    ]
    # The first period may start on any day (BFL 3 kap. 3 §); an enskild firma's first year may also run to 31 dec the
    # next year (förlängt räkenskapsår, max 18 months).
    is_first_period = is_first_fiscal_period(new_start, [p["period_start"] for p in others])

  if period["is_closed"] or period["locked_at"]:
    refusal = _closed_year_refusal(period, input_, new_start, new_end, is_first_period=is_first_period)
    if refusal is not None:
      return refusal

  if dates_move:
    entity_type = await resolve_company_entity_type(session, company_id)
    duration_issue = check_period_duration(new_start, new_end, is_first_period=is_first_period, calendar_year_only=fiscal_year_locked_to_calendar(entity_type))
    if duration_issue is not None:
      return _duration_failure(duration_issue, new_start, new_end)

    overlapping = await _overlapping(session, company_id, new_start, new_end, exclude_id=fiscal_period_id)
    if overlapping is not None:
      return _overlap_failure(overlapping)

    # Re-dating keeps the year contiguous with the years around its new dates (BFNAR 2013:2 continuity). The links are
    # made to say the same once the dates have moved (_relink_around_redated_year).
    predecessor = next((p for p in reversed(others) if p["period_end"] < new_start), None)
    successor = next((p for p in others if p["period_start"] > new_end), None)
    if predecessor is not None and new_start != add_days_iso(predecessor["period_end"], 1):
      expected_start = add_days_iso(predecessor["period_end"], 1)
      return _failure(
        "FISCAL_PERIOD_NOT_CONTIGUOUS",
        {"expected_start": expected_start, "preceding_period_id": predecessor["id"]},
        f"Räkenskapsåret måste börja {expected_start}, dagen efter att föregående räkenskapsår slutar.",
      )
    if successor is not None and new_end != add_days_iso(successor["period_start"], -1):
      expected_end = add_days_iso(successor["period_start"], -1)
      return _failure(
        "FISCAL_PERIOD_NOT_CONTIGUOUS",
        {"expected_end": expected_end, "following_period_id": successor["id"]},
        f"Räkenskapsåret måste sluta {expected_end}, dagen innan nästa räkenskapsår börjar.",
      )

    # What the year holds is checked in the same transaction that moves the dates, so nothing can land in between.
    try:
      async with session.begin_nested():
        result = await fiscal_period_redate.redate_fiscal_period(
          session, company_id, fiscal_period_id, date.fromisoformat(new_start), date.fromisoformat(new_end), new_name, dry_run, ctx.user_id
        )
    except Exception as err:
      return _write_failure(err, log)
    if not result["ok"]:
      return _redate_failure(result)

    if dry_run:
      changes = {key: input_[key] for key in ("name", "period_start", "period_end") if input_.get(key)}
      return OperationOutcome(ok=True, dry_run=True, preview={"fiscal_period_id": fiscal_period_id, "changes": changes})
    link = await _relink_around_redated_year(ctx, period, others, predecessor, successor)
    return OperationOutcome(ok=True, data={**result["period"], "previous_period_id": link})

  # Name only (dates sent unchanged are not a change).
  if not new_name:
    return OperationOutcome(ok=True, data=period)

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"fiscal_period_id": fiscal_period_id, "changes": {"name": new_name}})

  try:
    async with session.begin_nested():
      updated = (
        (
          await session.execute(
            text("UPDATE fiscal_periods SET name = :name WHERE id = CAST(:id AS text)::uuid AND company_id = :c RETURNING *"),
            {"name": new_name, "id": fiscal_period_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    return _write_failure(e, log)
  if updated is None:
    return _write_failure(None, log)
  return OperationOutcome(ok=True, data=pg_row(updated))


async def _relink_around_redated_year(
  ctx: OperationContext,
  moved: dict[str, Any],
  others: Sequence[dict[str, Any]],
  predecessor: dict[str, Any] | None,
  successor: dict[str, Any] | None,
) -> str | None:
  """Make the continuity links say what the dates say around a year that was just re-dated (redate_fiscal_period moves
  the dates only):
    - the year's own link is its predecessor, none for the earliest year (crm#1982);
    - the successor's link is the moved year;
    - any other year still pointing at the moved year no longer starts the day after it ends, so its link is cleared: a
      link only ever names the year ending the day before (resolve_previous_fiscal_period).
  Only links that are wrong are written. Best effort, like the relink after a create: the dates have moved, a failed
  link is logged, and every reader falls back to the dates. Answers the link the moved year ended up with."""

  async def set_link(period_id: str, previous_period_id: str | None) -> bool:
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("UPDATE fiscal_periods SET previous_period_id = CAST(CAST(:p AS text) AS uuid) WHERE id = CAST(:id AS text)::uuid AND company_id = :c"),
          {"p": previous_period_id, "id": period_id, "c": ctx.company_id},
        )
    except DBAPIError as e:
      ctx.log.error("failed to relink continuity chain after a re-date", error=repr(e), movedPeriodId=moved["id"], relinkPeriodId=period_id)
      return False
    return True

  link: str | None = moved["previous_period_id"]
  own_link = predecessor["id"] if predecessor is not None else None
  if link != own_link and await set_link(moved["id"], own_link):
    link = own_link
  for other in others:
    follows_moved = successor is not None and other["id"] == successor["id"]
    if follows_moved and other["previous_period_id"] != moved["id"]:
      await set_link(other["id"], moved["id"])
    if not follows_moved and other["previous_period_id"] == moved["id"]:
      await set_link(other["id"], None)
  return link


def _write_failure(error: Exception | None, log: Logger) -> OperationOutcome:
  """A failed fiscal_periods write as a code, for the update and the re-date."""
  msg = (pg_error_message(error) if isinstance(error, DBAPIError) else error_message(error) if error is not None else "") or ""
  # The enforce_period_start_day trigger (and the month-end CHECK) refuse boundaries the checks above let through only
  # on a race.
  if re.search(r"period_start|period_end|first of a month|1st of a month", msg):
    return _failure(
      "FISCAL_PERIOD_INVALID_DATES",
      {"rule": "database_boundary"},
      "Perioden måste sluta sista dagen i en månad. Efterföljande perioder måste börja den 1:a.",
    )
  log.error("fiscal period update failed", error=repr(error) if error is not None else "no row returned")
  return _failure("FISCAL_PERIOD_UPDATE_FAILED", {"reason": msg or None})


def _redate_failure(result: dict[str, Any]) -> OperationOutcome:
  """redate_fiscal_period's refusal as a code, every blocker named in Swedish."""
  if result.get("code") in ("PERIOD_NOT_FOUND", "FORBIDDEN"):
    return _failure(result["code"])
  blockers = result.get("blockers") or []
  return _failure("FISCAL_PERIOD_DATES_BLOCKED", {"blockers": blockers}, " ".join(["Datumen kan inte ändras.", *(b["message_sv"] for b in blockers)]))


async def _load_period(ctx: OperationContext, fiscal_period_id: str) -> dict[str, Any] | OperationOutcome:
  """One period of the company, or the PERIOD_NOT_FOUND failure."""
  try:
    period = await period_service.fetch_period(ctx.session, ctx.company_id, fiscal_period_id)
  except DBAPIError as e:
    ctx.log.error("fiscal period fetch failed", error=repr(e))
    return _failure("UNKNOWN_ERROR", error=e)
  if period is None:
    return _failure("PERIOD_NOT_FOUND")
  return period


def _period_failure(err: Exception) -> OperationOutcome:
  """A period_service refusal as a failure: the code it raised, and its sentence when it wrote one for the reader. An
  uncoded raise is a failure nobody planned for (a database error), kept as UNKNOWN_ERROR with the error."""
  spoken = user_facing_code(err)
  if spoken:
    return _failure(spoken, message_sv=error_message(err))
  code = getattr(err, "code", None)
  if isinstance(code, str) and has_error_entry(code):
    return _failure(code)
  return _failure("UNKNOWN_ERROR", error=err)


async def unlock_fiscal_period(ctx: OperationContext, fiscal_period_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Unlock a locked, not closed, räkenskapsår (clears locked_at)."""
  if dry_run:
    loaded = await _load_period(ctx, fiscal_period_id)
    if isinstance(loaded, OperationOutcome):
      return loaded
    if loaded["is_closed"]:
      return _failure("PERIOD_UNLOCK_CLOSED")
    if not loaded["locked_at"]:
      return _failure("PERIOD_UNLOCK_NOT_LOCKED")
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "fiscal_period_id": loaded["id"],
        "name": loaded["name"],
        "period_start": loaded["period_start"],
        "period_end": loaded["period_end"],
        "locked_at": loaded["locked_at"],
        "will_set_locked_at": None,
      },
    )
  try:
    period = await period_service.unlock_period(ctx.session, ctx.company_id, ctx.user_id, fiscal_period_id)
    return OperationOutcome(ok=True, data=period)
  except Exception as err:
    failure = _period_failure(err)
    if failure.code == "UNKNOWN_ERROR":
      ctx.log.error("failed to unlock period", error=repr(err))
    return failure


async def close_fiscal_period_externally(ctx: OperationContext, fiscal_period_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Klarmarkera: mark a migrated räkenskapsår as closed in the previous bookkeeping system."""
  if dry_run:
    loaded = await _load_period(ctx, fiscal_period_id)
    if isinstance(loaded, OperationOutcome):
      return loaded
    try:
      await period_service.assert_period_externally_closable(ctx.session, ctx.company_id, loaded)
    except Exception as err:
      return _period_failure(err)
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "fiscal_period_id": loaded["id"],
        "name": loaded["name"],
        "period_start": loaded["period_start"],
        "period_end": loaded["period_end"],
        "will_close": True,
        "will_lock": not loaded["locked_at"],
      },
    )
  try:
    period = await period_service.mark_period_closed_externally(ctx.session, ctx.company_id, ctx.user_id, fiscal_period_id)
    return OperationOutcome(ok=True, data=period)
  except Exception as err:
    failure = _period_failure(err)
    if failure.code == "UNKNOWN_ERROR":
      ctx.log.error("failed to mark period closed externally", error=repr(err))
    return failure


async def reopen_externally_closed_fiscal_period(ctx: OperationContext, fiscal_period_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Undo klarmarkera: reopen (and unlock) a räkenskapsår that was marked closed in a previous system."""
  if dry_run:
    loaded = await _load_period(ctx, fiscal_period_id)
    if isinstance(loaded, OperationOutcome):
      return loaded
    if not loaded["is_closed"]:
      return _failure("PERIOD_REOPEN_NOT_CLOSED")
    if not loaded["closed_externally"] or loaded["closing_entry_id"]:
      return _failure("PERIOD_REOPEN_NOT_EXTERNAL")
    return OperationOutcome(ok=True, dry_run=True, preview={"fiscal_period_id": loaded["id"], "name": loaded["name"], "will_reopen": True, "will_unlock": True})
  try:
    period = await period_service.reopen_externally_closed_period(ctx.session, ctx.company_id, ctx.user_id, fiscal_period_id)
    return OperationOutcome(ok=True, data=period)
  except Exception as err:
    failure = _period_failure(err)
    if failure.code == "UNKNOWN_ERROR":
      ctx.log.error("failed to reopen externally closed period", error=repr(err))
    return failure


# ── Remove an empty first year (crm#1450) ────────────────────────────────────────────────────────────────────────
# deleteEmptyFiscalPeriod with the delete_empty_fiscal_period RPC and its _preview (python_service), ported early by
# bookkeeping.delta.02 for DELETE /bookkeeping/fiscal-periods/{id}.

# Rows that point at a year but are checked by their own rule (journal_entries, voucher_sequences, sie_imports), the
# chain (fiscal_periods.previous_period_id, cleared on delete), and fiscal_period_frameworks: seeded with every year and
# removed with it (ON DELETE CASCADE), the year's framework, not something it holds.
_FK_CHECKED_ELSEWHERE = ("journal_entries", "voucher_sequences", "sie_imports", "fiscal_periods", "fiscal_period_frameworks")


async def _exists(session: AsyncSession, sql: str, params: dict[str, Any]) -> bool:
  return bool((await session.execute(text(f"SELECT EXISTS ({sql})"), params)).scalar_one())


async def delete_empty_fiscal_period_preview(session: AsyncSession, company_id: UUID | str, period_id: str, actor: UUID | str | None) -> dict[str, Any]:
  """delete_empty_fiscal_period_preview: whether delete_empty_fiscal_period would remove this räkenskapsår. ok with
  the period, or FISCAL_PERIOD_DELETE_BLOCKED with Swedish blockers, PERIOD_NOT_FOUND or FORBIDDEN."""
  params: dict[str, Any] = {"c": str(company_id), "id": period_id}
  role = None
  if actor is not None:
    role = (
      await session.execute(
        text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {**params, "u": str(actor)}
      )
    ).scalar_one_or_none()
  if actor is None or role is None or role == "viewer":
    return {"ok": False, "code": "FORBIDDEN"}

  row = (
    (
      await session.execute(
        text("SELECT fp.*, to_jsonb(fp) AS row_json FROM fiscal_periods fp WHERE fp.id = CAST(:id AS uuid) AND fp.company_id = CAST(:c AS uuid)"),
        params,
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    return {"ok": False, "code": "PERIOD_NOT_FOUND"}

  blockers: list[dict[str, Any]] = []
  # 1. Only the first year, and never the only one.
  others = "SELECT 1 FROM fiscal_periods o WHERE o.company_id = CAST(:c AS uuid) AND o.id <> CAST(:id AS uuid)"
  if await _exists(session, others + " AND o.period_start < :start", {**params, "start": row["period_start"]}):
    blockers.append(blocker("not_first_year", "Bara företagets första räkenskapsår kan tas bort."))
  if not await _exists(session, others, params):
    blockers.append(blocker("only_year", "Företaget måste ha minst ett räkenskapsår."))

  # 2. The year's own state.
  if row["is_closed"] or row["closed_externally"] or row["closing_entry_id"] is not None:
    blockers.append(blocker("period_closed", "Räkenskapsåret är stängt."))
  if row["locked_at"] is not None:
    blockers.append(blocker("period_locked", "Räkenskapsåret är låst. Lås upp det först."))
  if row["import_hold"] is not None:
    blockers.append(blocker("sie_import_hold", "En SIE-import pågår i räkenskapsåret. Slutför eller ångra importen först."))
  if row["opening_balance_review_import_id"] is not None:
    blockers.append(blocker("opening_balance_review", "Ingående balanser från en SIE-import väntar på granskning."))
  lock_through = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)"), params)
  ).scalar_one_or_none()
  if lock_through is not None and lock_through >= row["period_start"]:
    day = lock_through.isoformat()
    blockers.append(blocker("company_lock_date", f"Bokföringen är låst t.o.m. {day} och låset täcker räkenskapsåret.", locked_through=day))

  # 3. Nothing booked, drafted or numbered.
  count = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE fiscal_period_id = CAST(:id AS uuid)"), params)).scalar_one()
  if count > 0:
    message = (
      "Räkenskapsåret har en verifikation eller ett utkast. Bara ett tomt räkenskapsår kan tas bort."
      if count == 1
      else f"Räkenskapsåret har {count} verifikationer eller utkast. Bara ett tomt räkenskapsår kan tas bort."
    )
    blockers.append(blocker("has_entries", message, count=count))
  if await _exists(session, "SELECT 1 FROM voucher_sequences WHERE fiscal_period_id = CAST(:id AS uuid) AND last_number > 0", params):
    blockers.append(blocker("voucher_numbers_issued", "Verifikationsnummer har redan delats ut i räkenskapsåret."))
  if await _exists(session, "SELECT 1 FROM sie_imports WHERE fiscal_period_id = CAST(:id AS uuid)", params):
    blockers.append(blocker("sie_import", "En SIE-import hör till räkenskapsåret i importhistoriken."))

  # 4. Every other row that points at the year, read from the catalog.
  foreign_keys = (
    await session.execute(
      text("""
        SELECT c.conrelid::regclass::text AS tbl, quote_ident(a.attname) AS col
          FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
         WHERE c.contype = 'f'
           AND c.confrelid = 'public.fiscal_periods'::regclass
           AND c.conrelid::regclass::text <> ALL(:skip)
      """),
      {"skip": list(_FK_CHECKED_ELSEWHERE)},
    )
  ).all()
  linked = [tbl for tbl, col in foreign_keys if await _exists(session, f"SELECT 1 FROM {tbl} WHERE {col} = CAST(:id AS uuid)", params)]
  if linked:
    blockers.append(blocker("linked_records", f"Räkenskapsåret har kopplade uppgifter ({', '.join(linked)}).", tables=linked))

  # 5. A filed annual return for the year's label (getFiscalYearLabel).
  end = row["period_end"]
  label = str(end.year) if end.month == 12 else f"{end.year - 1}/{end.year}"
  filed = (
    await session.execute(
      text("""
        SELECT string_agg(DISTINCT tax_deadline_type, ', ') FROM deadlines
         WHERE company_id = CAST(:c AS uuid) AND tax_period = :label
           AND status IN ('submitted', 'confirmed') AND tax_deadline_type = ANY(:types)
      """),
      {**params, "label": label, "types": list(ANNUAL_FILING_TYPES)},
    )
  ).scalar_one()
  if filed is not None:
    blockers.append(blocker("annual_filing", "En deklaration eller årsredovisning för räkenskapsåret är redan inlämnad.", tax_period=label))

  if blockers:
    return {
      "ok": False,
      "code": "FISCAL_PERIOD_DELETE_BLOCKED",
      "blockers": blockers,
      "period": {
        "id": str(row["id"]),
        "name": row["name"],
        "period_start": row["period_start"].isoformat(),
        "period_end": row["period_end"].isoformat(),
      },
    }
  return {"ok": True, "period": row["row_json"]}


async def delete_empty_fiscal_period_rpc(session: AsyncSession, company_id: UUID | str, period_id: str, actor: UUID | str | None) -> dict[str, Any]:
  """delete_empty_fiscal_period: the preview's gate and every rule, then again under the row lock (FOR UPDATE conflicts
  with the FOR KEY SHARE lock a journal_entries insert takes on its period, so no verifikat lands in between), then
  the chain cleared, the row deleted and an audit_log row written."""
  check = await delete_empty_fiscal_period_preview(session, company_id, period_id, actor)
  if not check["ok"]:
    return check
  params = {"c": str(company_id), "id": period_id}
  await session.execute(text("SELECT 1 FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"), params)
  check = await delete_empty_fiscal_period_preview(session, company_id, period_id, actor)
  if not check["ok"]:
    return check
  period = check["period"]

  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE fiscal_periods SET previous_period_id = NULL WHERE company_id = CAST(:c AS uuid) AND previous_period_id = CAST(:id AS uuid)"),
        params,
      )
      await session.execute(text("DELETE FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), params)
  except DBAPIError as e:
    if getattr(getattr(e, "orig", None), "sqlstate", None) != "23503":
      raise
    # A row pointing at the year arrived after the reads above.
    return {"ok": False, "code": "FISCAL_PERIOD_DELETE_BLOCKED", "blockers": [blocker("linked_records", "Räkenskapsåret har kopplade uppgifter.")]}

  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, description)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), 'DELETE', 'fiscal_periods', CAST(:id AS uuid), CAST(:u AS uuid), CAST(:old AS jsonb), :d)
    """),
    {
      **params,
      "u": str(actor),
      "old": json.dumps(period),
      "d": f'Removed empty first fiscal period "{period["name"]}" ({period["period_start"]} to {period["period_end"]})',
    },
  )
  return {"ok": True, "period": period}


async def delete_empty_fiscal_period(ctx: OperationContext, fiscal_period_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """deleteEmptyFiscalPeriod: remove the company's first räkenskapsår while it holds nothing. The dry run (the MCP
  staging preview) reads the preview; the writer runs the same check again under the row lock before it deletes."""
  try:
    async with ctx.session.begin_nested():
      rpc = delete_empty_fiscal_period_preview if dry_run else delete_empty_fiscal_period_rpc
      result = await rpc(ctx.session, ctx.company_id, fiscal_period_id, ctx.user_id)
  except DBAPIError as e:
    ctx.log.error("fiscal period delete failed", error=pg_error_message(e))
    return _failure("UNKNOWN_ERROR", error=e)
  if not result["ok"]:
    if result["code"] in ("PERIOD_NOT_FOUND", "FORBIDDEN"):
      return _failure(result["code"])
    blockers = result.get("blockers") or []
    return _failure(
      "FISCAL_PERIOD_DELETE_BLOCKED",
      {"blockers": blockers},
      " ".join(["Räkenskapsåret kan inte tas bort.", *(b["message_sv"] for b in blockers)]),
    )
  period = result["period"]
  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "fiscal_period_id": period["id"],
        "name": period["name"],
        "period_start": period["period_start"],
        "period_end": period["period_end"],
        "will": "remove this empty first fiscal year; the next year becomes the first",
      },
    )
  return OperationOutcome(ok=True, data=period)
