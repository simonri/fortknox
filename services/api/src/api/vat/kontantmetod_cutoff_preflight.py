"""Pre-flight of the kontantmetoden year-end cut-off (src/lib/vat/kontantmetod-cutoff-preflight.ts, #3440): run by the
staging tool and again by the executor, before any write.

The cut-off writes on two kinds of dates: the carries on period_end (the closed year's last VAT period) and, for an invoice
paid after period end before the cut-off was posted, a storno and a rättelse on the date of the cash verifikat they correct.
Each date must be writable, and a date inside a VAT period already filed changes a filed momsdeklaration.

- A locked or closed date refuses with KONTANTMETOD_CUTOFF_PERIOD_LOCKED. The database triggers would refuse the write anyway;
  this says which date and why before a partial run starts.
- A date inside a filed VAT period refuses with KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED unless the approver acknowledged that
  period by its tax_period label. Acknowledged, the cut-off posts on the same dates (the moms belongs to that period, it is
  not moved), and the result lists amended_vat_periods_required: for each such period a rättad momsdeklaration has to be filed.
  Voluntarily and before Skatteverket finds it, the correction carries no skattetillägg.
- The date of a payment verifikat the cut-off cannot correct by rule (the manual lists) is not written by the cut-off and
  refuses nothing, but a filed VAT period it falls in is reported in amended_vat_periods_required too: that verifikat declared
  the moms a second time there, and the manual correction changes a filed momsdeklaration.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, Protocol, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.public_v1 import service as public_v1
from api.vat import filed_period_for_date
from api.vat.filed_period_for_date import FiledVatPeriod, distinct_filed_vat_periods

type LockReason = Literal["company_lock_date_covers", "period_locked_at_set", "period_is_closed", "no_fiscal_period", "lookup_failed"]


class CutoffPassed(TypedDict):
  ok: Literal[True]
  # Filed periods the approver acknowledged, or a manual correction falls in: each needs a rättad momsdeklaration.
  amended_vat_periods_required: list[FiledVatPeriod]


class CutoffPeriodLocked(TypedDict):
  ok: Literal[False]
  code: Literal["KONTANTMETOD_CUTOFF_PERIOD_LOCKED"]
  date: str
  reason: LockReason
  message_sv: str
  message_en: str


class CutoffVatPeriodFiled(TypedDict):
  ok: Literal[False]
  code: Literal["KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED"]
  filed: list[FiledVatPeriod]  # The filed periods not acknowledged.
  message_sv: str
  message_en: str


type KontantmetodCutoffPreflight = CutoffPassed | CutoffPeriodLocked | CutoffVatPeriodFiled


class DatedCorrection(Protocol):
  """A cash verifikat the cut-off corrects (PaidBeforePosting)."""

  @property
  def entry_date(self) -> str: ...


def kontantmetod_cutoff_write_dates(period_end: str, plans: Sequence[Any], corrections: Iterable[DatedCorrection]) -> list[str]:
  """kontantmetodCutoffWriteDates: every date the cut-off would write on: period_end when there is anything to carry, and
  the date of each cash verifikat it corrects (the storno and the rättelse keep that date). Sorted, unique."""
  dates = {item.entry_date for item in corrections}
  if plans:
    dates.add(period_end)
  return sorted(dates)


_LOCK_REASON_SV: dict[str, str] = {
  "company_lock_date_covers": "bokföringen är låst till och med ett senare datum",
  "period_locked_at_set": "räkenskapsperioden är låst",
  "period_is_closed": "räkenskapsåret är stängt",
  "no_fiscal_period": "det saknas räkenskapsperiod",
  "lookup_failed": "låsstatusen för datumet kunde inte läsas",
}


def describe_filed_vat_periods_sv(periods: Sequence[FiledVatPeriod]) -> str:
  """describeFiledVatPeriodsSv: "2026-Q4 (inlämnad 2027-02-12)", comma-separated."""
  return ", ".join(f"{p['tax_period']} (inlämnad {p['filed_on']})" for p in periods)


def _locked(date: str, reason: LockReason) -> CutoffPeriodLocked:
  # A failed lock read fails closed (check_period_lock answers locked) and is retryable: nothing needs to be unlocked.
  unread = reason == "lookup_failed"
  return {
    "ok": False,
    "code": "KONTANTMETOD_CUTOFF_PERIOD_LOCKED",
    "date": date,
    "reason": reason,
    "message_sv": f"Kontantmetodens bokslutsavgränsning behöver bokföra den {date}, men {_LOCK_REASON_SV[reason]}. "
    + ("Försök igen om en stund." if unread else "Flytta tillbaka låsdatumet för bokföringen eller lås upp perioden och försök igen."),
    "message_en": f"The kontantmetoden cut-off has to book on {date}, and its lock state could not be read. Nothing was staged; try again shortly."
    if unread
    else f"The kontantmetoden cut-off has to book on {date}, which is locked ({reason}). "
    + "Move the company lock date back (the settings ask you to acknowledge any filed VAT period it reopens) or unlock the fiscal period, "
    + "then stage the cut-off again.",
  }


def _covering(filed_by_date: Mapping[str, FiledVatPeriod], dates: Sequence[str]) -> list[FiledVatPeriod]:
  return distinct_filed_vat_periods({date: filed_by_date[date] for date in dates if date in filed_by_date})


async def kontantmetod_cutoff_preflight(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  dates: Sequence[str],
  acknowledged_filed_vat_periods: Sequence[str] = (),
  manual_correction_dates: Sequence[str] = (),
) -> KontantmetodCutoffPreflight:
  """kontantmetodCutoffPreflight: check that every date in `dates` is writable and outside an unacknowledged filed VAT
  period. Reads only; never writes. `manual_correction_dates` are the dates of payment verifikat left for manual correction:
  never refused and never lock-checked (the cut-off does not write there), but a filed VAT period covering one is added to
  amended_vat_periods_required."""
  dates = sorted(set(dates))
  manual_dates = sorted({date for date in manual_correction_dates if date})
  if not dates and not manual_dates:
    return {"ok": True, "amended_vat_periods_required": []}

  for date in dates:
    verdict = await public_v1.check_period_lock(session, company_id, date)
    if verdict["locked"]:
      return _locked(date, verdict.get("reason") or "period_locked_at_set")

  filed_by_date = await filed_period_for_date.filed_vat_periods_of_dates(session, company_id, [*dates, *manual_dates])
  filed = _covering(filed_by_date, dates)
  unacknowledged = [period for period in filed if period["tax_period"] not in acknowledged_filed_vat_periods]
  if unacknowledged:
    message_sv = (
      "Kontantmetodens bokslutsavgränsning ändrar momsen i en momsperiod som redan är deklarerad: "
      + f"{describe_filed_vat_periods_sv(unacknowledged)}. Bekräfta perioden för att bokföra ändå; "
      + "lämna sedan en rättad momsdeklaration för perioden."
    )
    message_en = (
      "The kontantmetoden cut-off changes the moms of a VAT period already filed: "
      + f"{', '.join(period['tax_period'] for period in unacknowledged)}. "
      + "Nothing was staged. To post it anyway, stage again with acknowledge_filed_vat_periods listing these tax periods; "
      + "a corrected momsdeklaration must then be filed for each of them."
    )
    return {
      "ok": False,
      "code": "KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED",
      "filed": unacknowledged,
      "message_sv": message_sv,
      "message_en": message_en,
    }
  amended = {period["tax_period"]: period for period in filed}
  for period in _covering(filed_by_date, manual_dates):
    amended.setdefault(period["tax_period"], period)
  return {"ok": True, "amended_vat_periods_required": sorted(amended.values(), key=lambda period: period["period_start"])}
