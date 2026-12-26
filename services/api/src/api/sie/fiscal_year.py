"""The fiscal year of an SIE file without #RAR (voucherDate, resolveSIEFiscalYear and applySIEFiscalYear of
src/lib/import/sie-jobs.ts)."""

from datetime import date, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.sie.import_jobs import SIEJobValidationError

# The longest a fiscal year can be: an extended first or changed year.
_MAX_FISCAL_YEAR_MONTHS = 18


def voucher_date(voucher: dict[str, Any]) -> str:
  value = voucher.get("date")
  if not isinstance(value, date):
    raise SIEJobValidationError("Verifikationsdatum saknas.")
  return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"


def _spans_more_than_a_fiscal_year(first: str, last: str) -> bool:
  year, month, day = map(int, first.split("-"))
  months = month - 1 + _MAX_FISCAL_YEAR_MONTHS
  # A day the month lacks rolls into the next one, as Date.UTC does.
  limit = date(year + months // 12, months % 12 + 1, 1) + timedelta(days=day - 1)
  return last >= limit.isoformat()


def apply_sie_fiscal_year(parsed: dict[str, Any], start: str, end: str) -> None:
  parsed["header"]["fiscalYears"].append({"yearIndex": 0, "start": start, "end": end})
  parsed["stats"]["fiscalYearStart"] = start
  parsed["stats"]["fiscalYearEnd"] = end


async def resolve_sie_fiscal_year(session: AsyncSession, company_id: UUID | str, parsed: dict[str, Any]) -> None:
  """SIE 4I may omit #RAR: the year is then the one company year that contains every verifikat, set on `parsed`.

  Verifikat over more than one year (Fortnox's "Kundfakturor och inbetalningar") are a partial export a full SIE of the
  same years already carries, so no year is created for them: the refusal says what to export instead."""
  if parsed["stats"].get("fiscalYearStart") and parsed["stats"].get("fiscalYearEnd"):
    return
  if not parsed["vouchers"]:
    raise SIEJobValidationError("SIE-filen saknar räkenskapsår.")
  dates = sorted(map(voucher_date, parsed["vouchers"]))
  first, last = dates[0], dates[-1]
  # Every company year the file's dates touch; the containing one is among them.
  touched = await attempt(
    session,
    "SELECT period_start::text AS start, period_end::text AS end FROM fiscal_periods WHERE company_id = :c "
    + "AND period_start <= CAST(CAST(:last AS text) AS date) AND period_end >= CAST(CAST(:first AS text) AS date) ORDER BY period_start",
    {"c": company_id, "first": first, "last": last},
  )
  if touched.error is not None:
    raise touched.error
  containing = [period for period in touched.rows if period["start"] <= first and period["end"] >= last]
  if len(containing) == 1:
    apply_sie_fiscal_year(parsed, containing[0]["start"], containing[0]["end"])
    return
  if not containing and (len(touched.rows) > 1 or _spans_more_than_a_fiscal_year(first, last)):
    raise SIEJobValidationError(
      f"SIE-filen saknar räkenskapsår (#RAR) och verifikationerna sträcker sig över mer än ett räkenskapsår ({first} till {last}). "
      + "En sådan fil, till exempel Fortnox export Kundfakturor och inbetalningar, är en delexport med bara en del av bokföringen. "
      + "Exportera i stället hela bokföringen som SIE typ 4, en fil per räkenskapsår. "
      + "Är räkenskapsåren redan importerade finns verifikationerna redan i bokföringen: importera inte filen ovanpå, då bokförs de två gånger. "
      + "Ska bara filens verifikationer läggas till, exportera en fil per räkenskapsår."
    )
  raise SIEJobValidationError(f"SIE-filen saknar #RAR. Skapa ett räkenskapsår som omfattar filens datum ({first} till {last}) först.")
