"""Reads and writes of the momsdeklaration filing record (src/lib/vat/filing-record-store.ts, issues #2746, #2786). See
filing_record.py for why the record is the period's completed moms deadline and how a period is keyed.

Every entry point reads the company's VAT settings and recorded räkenskapsår first: the fiscal-year end month places a yearly
period (its tax_period label and its dates), and the rest builds a missing deadline row the way the generator would. The
three cadences then take one path; only _period_range branches on yearly.

Inputs are the TS's objects as mappings: a period is `{periodType, year, period}` (VatFilingPeriodInput; for yearly, `year` is
the year the räkenskapsår ends and `period` 1), and marking adds `filedOn` (`YYYY-MM-DD`), `reference` (left out keeps the
stored one, None clears it) and `userId` (attribution on a row the call creates; never overwrites an existing one).

Results are the TS's too: `{"ok": True, ...}` or `{"ok": False, "code": ...}`. The codes: VAT_FILING_PERIOD_NOT_ENDED,
VAT_FILING_DATE_BEFORE_PERIOD_END, VAT_FILING_DATE_IN_FUTURE, VAT_FILING_NOT_FOUND, VAT_FILING_CONFIRMED_BY_SKATTEVERKET, and
CONFLICT when the deadline row changed between the read and the guarded write for a reason other than a Skatteverket
confirmation: safe to retry as is.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import is_past_due, today_iso_stockholm
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.deadlines.service import create_linked_report_period
from api.reports.service import helarsmoms_has_eu_trade
from api.tax.deadline_config import (
  DeadlineFiscalYear,
  DeadlineInstance,
  fiscal_year_end_key,
  fiscal_year_end_month_in,
  fiscal_year_for_deadlines,
  fiscal_years_ending_in,
  get_vat_deadline_for_period,
)
from api.tax.fiscal_year_eu_trade import read_recorded_eu_trade_years
from api.tax.swedish_holidays import get_next_banking_day
from api.vat.filing_record import (
  KEEP_REFERENCE,
  VatFilingPeriodType,
  VatFilingRecord,
  parse_vat_filing_reference,
  vat_filing_date_problem,
  vat_filing_deadline_type,
  vat_filing_label_fiscal_year_end_month,
  vat_filing_period_from_tax_period,
  vat_filing_period_range,
  vat_filing_tax_period,
  with_vat_filing_reference,
)
from api.vat.filing_settings_repository import VatFilingSettingsRepository
from api.vat.repository import VatFilingRepository

log = create_logger("vat/filing-record-store")

# The partial unique index that allows one live filing record per period (20261109060000).
_VAT_FILING_PERIOD_UNIQUE_INDEX = "idx_deadlines_vat_filing_period_unique"


class VatFilingPeriodPlacement(TypedDict):
  """The period as a caller named it, placed in time."""

  period_type: VatFilingPeriodType
  year: int
  period: int
  tax_period: str
  period_start: str
  period_end: str


class VatPeriodDeadline(VatFilingPeriodPlacement):
  # YYYY-MM-DD the declaration is due, which is also the day its payment must be on the skattekonto (62 kap. 3 § SFL): the
  # period's deadline row when there is one (the date the deadline list shows), else the date the generator would give it.
  # None when no date can be placed (a yearly period without the company's legal form or filing profile).
  due_date: str | None
  # The period's moms deadline is completed: filed through the connection or marked by hand.
  filed: bool


@dataclass(frozen=True)
class _FilingSettings:
  row: RowMapping | None
  calendar: dict[str, Any]

  def fiscal_year_end_month(self, year: int) -> int:
    """Month (1-12) the räkenskapsår ending in a year ends: places yearly periods."""
    return fiscal_year_end_month_in(year, self.calendar)

  def fiscal_year_start(self, year: int, end_month: int) -> str | None:
    """First day of the räkenskapsår ending in that month of that year, when one does."""
    return next((fy.start for fy in fiscal_years_ending_in([year], self.calendar) if fy.end_month == end_month), None)


async def _load_filing_settings(filings: VatFilingRepository) -> _FilingSettings:
  repository = VatFilingSettingsRepository(filings.session, filings.company_id)
  row = await repository.get_settings()
  years = [
    fiscal_year_for_deadlines({"name": fy["name"], "period_start": fy["period_start"].isoformat(), "period_end": fy["period_end"].isoformat()})
    for fy in await repository.list_fiscal_periods()
  ]
  return _FilingSettings(row=row, calendar={**(row or {}), "fiscal_years": years})


async def _recorded_eu_trade(session: AsyncSession, company_id: UUID | str, key: str) -> bool:
  """Whether the nightly job recorded EU trade for the helårsmoms period ending in that month. A failed read is logged and
  read as not recorded: the date only places a row the generator has not written, and a filing or the forecast must not fail
  over it."""
  try:
    async with session.begin_nested():
      return key in (await read_recorded_eu_trade_years(session, company_id)).get(str(company_id), [])
  except Exception as err:  # the TS catches whatever the read rejected with
    log.warn("recorded EU trade could not be read; the helårsmoms date follows the setting", {"companyId": str(company_id), "error": str(err)})
    return False


def _period_range(period_type: VatFilingPeriodType, year: int, period: int, end_month: int, settings: _FilingSettings) -> dict[str, str]:
  """The period's first and last day. A helårsmoms period is the räkenskapsår itself, of whatever length (BFL 3 kap.): a
  change to a filed period is read over this range (lib/vat/filed-period-changes.ts), so an extended first year counts from
  its own first day."""
  span = vat_filing_period_range(period_type, year, period, end_month)
  if period_type != "yearly":
    return span
  return {**span, "start": settings.fiscal_year_start(year, end_month) or span["start"]}


def _placement(period: Mapping[str, Any], settings: _FilingSettings) -> VatFilingPeriodPlacement:
  end_month = settings.fiscal_year_end_month(period["year"])
  span = _period_range(period["periodType"], period["year"], period["period"], end_month, settings)
  return {
    "period_type": period["periodType"],
    "year": period["year"],
    "period": period["period"],
    "tax_period": vat_filing_tax_period(period["periodType"], period["year"], period["period"], end_month),
    "period_start": span["start"],
    "period_end": span["end"],
  }


def _filed_on_to_completed_at(filed_on: str) -> datetime:
  """A manual filing is stored at noon UTC on the filed date so the Stockholm calendar day read back is the day the user
  entered, whatever the server's clock offset. Rows completed by the kvittens cron carry the real instant."""
  return datetime.fromisoformat(f"{filed_on}T12:00:00+00:00")


def _to_record(row: RowMapping, settings: _FilingSettings) -> VatFilingRecord | None:
  tax_period = row["tax_period"]
  parsed = vat_filing_period_from_tax_period(tax_period)
  if parsed is None or row["completed_at"] is None:
    return None
  end_month = vat_filing_label_fiscal_year_end_month(tax_period, settings.fiscal_year_end_month(parsed["year"]))
  span = _period_range(parsed["period_type"], parsed["year"], parsed["period"], end_month, settings)
  return {
    "deadline_id": str(row["id"]),
    **parsed,
    "tax_period": tax_period,
    "period_start": span["start"],
    "period_end": span["end"],
    "filed_on": today_iso_stockholm(row["completed_at"]),
    "source": "skatteverket" if row["status"] == "confirmed" else "manual",
    "reference": parse_vat_filing_reference(row["notes"]),
  }


def _written_record(row: RowMapping | None, settings: _FilingSettings, action: str) -> VatFilingRecord:
  record = _to_record(row, settings) if row is not None else None
  if record is None:
    raise RuntimeError(f"vat filing: {action} deadline row did not read back as a filing")
  return record


def _confirmed_record(row: RowMapping, settings: _FilingSettings) -> VatFilingRecord | None:
  """The record of a filing Skatteverket has confirmed (kvittens observed), or None for any other row state. The one state
  manual actions must not touch; the guarded updates in the repository filter on its exact negation."""
  return _to_record(row, settings) if row["is_completed"] and row["status"] == "confirmed" else None


async def _find_period_row(repository: VatFilingRepository, period: Mapping[str, Any], settings: _FilingSettings) -> RowMapping | None:
  end_month = settings.fiscal_year_end_month(period["year"])
  return await repository.find_period_row(vat_filing_tax_period(period["periodType"], period["year"], period["period"], end_month))


async def list_vat_filings(session: AsyncSession, company_id: UUID | str) -> list[VatFilingRecord]:
  """listVatFilings: every VAT period the company has on record as filed, newest first."""
  repository = VatFilingRepository(session, company_id)
  settings = await _load_filing_settings(repository)
  records = [_to_record(row, settings) for row in await repository.list_completed()]
  return [record for record in records if record is not None]


def _is_period_record_conflict(error: DBAPIError) -> bool:
  """Another writer completed the period between our read and our write (two kvittens reads, or a manual mark racing one): the
  database kept one filing record and refused ours. The caller reads again and takes the existing-row path, which returns a
  confirmation unchanged or upgrades a manual mark."""
  return getattr(error.orig, "sqlstate", None) == "23505" and _VAT_FILING_PERIOD_UNIQUE_INDEX in str(error.orig)


async def _retry_on_period_conflict[T](once: Callable[[], Awaitable[T]]) -> T:
  try:
    return await once()
  except DBAPIError as error:
    if not _is_period_record_conflict(error):
      raise
  return await once()


async def _resolve_mark(
  repository: VatFilingRepository, filing: Mapping[str, Any], today: str
) -> tuple[str, None, None] | tuple[None, _FilingSettings, RowMapping | None]:
  """The shared first half of marking: the date rules (a refusal code), then the period's row. The dry run stops here; the
  write continues from the same state."""
  settings = await _load_filing_settings(repository)
  problem = vat_filing_date_problem(filing, today, settings.fiscal_year_end_month(filing["year"]))
  if problem:
    return problem, None, None
  return None, settings, await _find_period_row(repository, filing, settings)


async def preview_mark_vat_period_filed(
  session: AsyncSession, company_id: UUID | str, filing: Mapping[str, Any], *, today: str | None = None
) -> dict[str, Any]:
  """previewMarkVatPeriodFiled: what mark_vat_period_filed would do, with the same checks and reads and no write (the dry run
  of the v1 door and the preview an MCP approver sees): the refusal the real call would give, or `{ok, would_mark, effect,
  current}`. `effect` is `create` (no deadline row yet), `update` (the row is completed or re-dated), or `unchanged` (the
  period is confirmed at Skatteverket, which a manual mark never relabels)."""
  problem, settings, existing = await _resolve_mark(VatFilingRepository(session, company_id), filing, today or today_iso_stockholm())
  if settings is None:
    return {"ok": False, "code": problem}
  if "reference" in filing:
    reference = js_trim(filing["reference"] or "") or None
  else:
    reference = parse_vat_filing_reference(existing["notes"] if existing is not None else None)
  confirmed = _confirmed_record(existing, settings) if existing is not None else None
  return {
    "ok": True,
    "would_mark": {**_placement(filing, settings), "filed_on": filing["filedOn"], "reference": reference},
    "effect": "unchanged" if confirmed else "update" if existing is not None else "create",
    "current": _to_record(existing, settings) if existing is not None and existing["is_completed"] else None,
  }


async def mark_vat_period_filed(session: AsyncSession, company_id: UUID | str, filing: Mapping[str, Any], *, today: str | None = None) -> dict[str, Any]:
  """markVatPeriodFiled: record that the period's momsdeklaration has been filed, outside the Skatteverket connection
  (skatteverket.se by hand, another system, an ombud). Completes the period's moms deadline with status 'submitted'; when the
  company has no deadline row for the period (deadlines never generated, or the period predates the generator's window) one is
  created so the record exists either way. The generator keeps completed rows, so the record survives regeneration.

  A period already confirmed at Skatteverket (kvittens observed by the cron) is returned unchanged: the receipt is the
  stronger fact. Answers `{ok, record, created, changed}` or a refusal."""
  return await _retry_on_period_conflict(lambda: _mark_once(session, company_id, filing, today or today_iso_stockholm()))


async def _mark_once(session: AsyncSession, company_id: UUID | str, filing: Mapping[str, Any], today: str) -> dict[str, Any]:
  repository = VatFilingRepository(session, company_id)
  problem, settings, existing = await _resolve_mark(repository, filing, today)
  if settings is None:
    return {"ok": False, "code": problem}
  reference = filing.get("reference", KEEP_REFERENCE)

  if existing is not None:
    confirmed = _confirmed_record(existing, settings)
    if confirmed:
      return {"ok": True, "record": confirmed, "created": False, "changed": False}
    updated = await repository.mark_unless_confirmed(
      existing["id"],
      {
        "is_completed": True,
        "completed_at": _filed_on_to_completed_at(filing["filedOn"]),
        "status": "submitted",
        "status_changed_at": datetime.now(UTC),
        "notes": with_vat_filing_reference(existing["notes"], reference),
      },
    )
    if updated is None:
      # Zero rows: the row changed under us. If Skatteverket confirmed it, that is the answer; anything else (the generator
      # replaced a pending row mid-flight) is a conflict the caller retries.
      current = await _find_period_row(repository, filing, settings)
      now_confirmed = _confirmed_record(current, settings) if current is not None else None
      if now_confirmed:
        return {"ok": True, "record": now_confirmed, "created": False, "changed": False}
      return {"ok": False, "code": "CONFLICT"}
    return {"ok": True, "record": _written_record(updated, settings, "updated"), "created": False, "changed": True}

  created = await _insert_completed_period_row(
    session,
    company_id,
    filing,
    settings,
    status="submitted",
    completed_at=_filed_on_to_completed_at(filing["filedOn"]),
    notes=with_vat_filing_reference(None, reference),
    user_id=filing.get("userId"),
  )
  return {"ok": True, "record": _written_record(created, settings, "inserted"), "created": True, "changed": True}


async def vat_period_deadline(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> VatPeriodDeadline:
  """vatPeriodDeadline: the period's due date and filing state, read the way the filing record reads them."""
  repository = VatFilingRepository(session, company_id)
  settings = await _load_filing_settings(repository)
  row = await _find_period_row(repository, period, settings)
  if row is not None:
    due_date: str | None = row["due_date"].isoformat()
  else:
    placed = await _generated_due_date(session, company_id, period, settings)
    due_date = placed[1].isoformat() if placed else None
  return {**_placement(period, settings), "due_date": due_date, "filed": row is not None and row["is_completed"] is True}


async def vat_period_tax_label(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> str:
  """vatPeriodTaxLabel: the deadline generator's tax_period for a period, on the company's own years."""
  settings = await _load_filing_settings(VatFilingRepository(session, company_id))
  return _placement(period, settings)["tax_period"]


async def _generated_due_date(
  session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], settings: _FilingSettings
) -> tuple[DeadlineInstance, date] | None:
  """The period's statutory day as the generator places it (api.tax.deadline_config), moved to the next banking day; None when
  it cannot be placed. A helårsmoms period the nightly job saw EU trade in takes the earlier date, as on the generator's row
  (vat_eu_trade_fiscal_years); read only for a yearly period whose setting is not on, the one case it changes."""
  row = settings.row
  end_month = settings.fiscal_year_end_month(period["year"])
  books_show_eu_trade = (
    await _recorded_eu_trade(session, company_id, fiscal_year_end_key(DeadlineFiscalYear(end_year=period["year"], end_month=end_month, start="")))
    if period["periodType"] == "yearly" and row is not None and row["vat_has_eu_trade"] is not True
    else False
  )
  instance = get_vat_deadline_for_period(
    period["periodType"],
    period["year"],
    period["period"],
    {
      "vat_taxable_base_over_40m": row is not None and row["vat_taxable_base_over_40m"] is True,
      "entity_type": row["entity_type"] if row is not None else None,
      "fiscal_year_start_month": end_month % 12 + 1,
      "vat_has_eu_trade": helarsmoms_has_eu_trade(row["vat_has_eu_trade"], books_show_eu_trade) if row is not None else None,
      "vat_filing_method": row["vat_filing_method"] if row is not None else None,
    },
  )
  if instance is None:
    return None
  return instance, get_next_banking_day(instance.raw_date)


async def _insert_completed_period_row(
  session: AsyncSession,
  company_id: UUID | str,
  period: Mapping[str, Any],
  settings: _FilingSettings,
  *,
  status: str,
  completed_at: datetime,
  notes: str | None,
  user_id: UUID | str | None,
) -> RowMapping:
  """Insert the period's moms deadline row, already completed, the way the generator would build it (same title, due date,
  tax_period and linked period). Used when the company has no row for the period: deadlines never generated, or the period
  predates the generator's window (a company created after the period's due date gets no row for it, yet may still file
  it)."""
  placed = await _generated_due_date(session, company_id, period, settings)
  # Only a yearly period can land here: its due date needs the company's legal form and filing profile, and a company without
  # a settings row has neither.
  if placed is None:
    raise RuntimeError("vat filing: no deadline instance for the VAT period")
  instance, due_date = placed
  return await VatFilingRepository(session, company_id).insert_completed(
    {
      "user_id": UUID(str(user_id)) if user_id is not None else None,
      "title": f"Momsdeklaration {instance.period_label}",
      "due_date": due_date,
      "deadline_type": "tax",
      "priority": "important",
      "is_completed": True,
      "completed_at": completed_at,
      "source": "system",
      "status": status,
      "status_changed_at": datetime.now(UTC),
      "notes": notes,
      "tax_deadline_type": vat_filing_deadline_type(period["periodType"]),
      "tax_period": instance.period,
      "linked_report_type": "vat",
      "linked_report_period": create_linked_report_period(instance.period),
      "reminder_offsets": [14, 7, 1, 0],
      "is_auto_generated": True,
    }
  )


async def record_vat_filing_confirmed(
  session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], *, now: datetime | None = None, user_id: UUID | str | None = None
) -> dict[str, Any]:
  """recordVatFilingConfirmed: record a filing Skatteverket has confirmed (a declaration observed at /inlamnat after the user
  signed it): the period's moms deadline becomes completed with status 'confirmed', or is created that way when the company has
  no row for the period. A manual 'submitted' mark is upgraded, since the kvittens is the stronger fact; its stored reference
  is kept. Answers `{record, created, changed}`.

  Without the insert, a period filed through the connection but missing from the deadline calendar left no record at all, and
  the momsdeklaration page kept opening the filed period (PostHog ticket 47)."""
  return await _retry_on_period_conflict(lambda: _confirm_once(session, company_id, period, now or datetime.now(UTC), user_id))


async def _confirm_once(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], now: datetime, user_id: UUID | str | None) -> dict[str, Any]:
  repository = VatFilingRepository(session, company_id)
  settings = await _load_filing_settings(repository)
  existing = await _find_period_row(repository, period, settings)

  if existing is not None:
    confirmed = _confirmed_record(existing, settings)
    if confirmed:
      return {"record": confirmed, "created": False, "changed": False}
    # Upgrading a manual 'submitted' mark keeps the user's filed-on date: the kvittens confirms that filing, it does not move
    # when it happened.
    completed_at = existing["completed_at"] if existing["is_completed"] and existing["completed_at"] else now
    updated = await repository.confirm(existing["id"], {"is_completed": True, "completed_at": completed_at, "status": "confirmed", "status_changed_at": now})
    return {"record": _written_record(updated, settings, "confirmed"), "created": False, "changed": True}

  created = await _insert_completed_period_row(session, company_id, period, settings, status="confirmed", completed_at=now, notes=None, user_id=user_id)
  return {"record": _written_record(created, settings, "inserted"), "created": True, "changed": True}


async def _resolve_unmark(
  repository: VatFilingRepository, period: Mapping[str, Any]
) -> tuple[str, None, None, None] | tuple[None, _FilingSettings, RowMapping, VatFilingRecord]:
  """The shared first half of unmarking: the period's row and whether a manual action may put it back to pending (else a
  refusal code). The dry run stops here."""
  settings = await _load_filing_settings(repository)
  existing = await _find_period_row(repository, period, settings)
  record = _to_record(existing, settings) if existing is not None and existing["is_completed"] else None
  if existing is None or record is None:
    return "VAT_FILING_NOT_FOUND", None, None, None
  if existing["status"] == "confirmed":
    return "VAT_FILING_CONFIRMED_BY_SKATTEVERKET", None, None, None
  return None, settings, existing, record


async def preview_unmark_vat_period_filed(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> dict[str, Any]:
  """previewUnmarkVatPeriodFiled: what unmark_vat_period_filed would do (`{ok, would_unmark, current}`), with the same refusals
  and no write."""
  code, settings, _, record = await _resolve_unmark(VatFilingRepository(session, company_id), period)
  if settings is None:
    return {"ok": False, "code": code}
  return {"ok": True, "would_unmark": _placement(period, settings), "current": record}


async def unmark_vat_period_filed(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], *, today: str | None = None) -> dict[str, Any]:
  """unmarkVatPeriodFiled: undo a manual filing mark; the deadline goes back to pending and the reference line leaves its
  notes. A filing confirmed at Skatteverket is refused: the kvittens is a fact this action has no standing to erase. Answers
  `{ok, deadline_id}` or a refusal."""
  repository = VatFilingRepository(session, company_id)
  code, settings, existing, _ = await _resolve_unmark(repository, period)
  if settings is None or existing is None:
    return {"ok": False, "code": code}
  overdue = is_past_due(existing["due_date"].isoformat(), today or today_iso_stockholm())
  updated = await repository.unmark_unless_confirmed(
    existing["id"],
    {
      "is_completed": False,
      "completed_at": None,
      # The nightly status engine only advances pending statuses, so the row is put straight where that engine would have it.
      "status": "overdue" if overdue else "upcoming",
      "status_changed_at": datetime.now(UTC),
      "notes": with_vat_filing_reference(existing["notes"], None),
    },
  )
  if updated is None:
    # Nothing was unmarked, so never report success. Say why instead.
    current = await _find_period_row(repository, period, settings)
    confirmed = current is not None and _confirmed_record(current, settings) is not None
    return {"ok": False, "code": "VAT_FILING_CONFIRMED_BY_SKATTEVERKET" if confirmed else "VAT_FILING_NOT_FOUND"}
  return {"ok": True, "deadline_id": str(existing["id"])}
