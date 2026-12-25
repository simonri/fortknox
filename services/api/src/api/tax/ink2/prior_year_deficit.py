"""Last year's underskott as this app's INK2 for that year declares it (INK2S 4.16, carried to point 1.2), for a year whose
4.14 a is empty. Port of src/lib/reports/ink2/prior-year-deficit.ts, ported early by tax.api.01.

Without the underskottsregister (BOLAGET), 4.14 a is only what the owner types in the year-end step, so an owner who forgets
it declares the whole överskott and pays bolagsskatt on income the deficit should have covered. The figure is not entered
for them: Skatteverket's beslut fastställer the underskott, which can differ (a beloppsspärr after an ownership change, a
deficit already used), so it is said, with where it comes from, and left to the owner to enter.

The previous fiscal year is the one ending the day before this one starts (resolve_previous_fiscal_period): a deficit from a
year across a gap is not last year's.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.tax.ink2.balances import amount_of, whole_kronor


@dataclass(frozen=True, slots=True)
class PriorYearDeficit:
  fiscal_period_name: str
  # Whole kronor, INK2S 4.16 of that year.
  deficit: int


async def prior_year_deficit(
  session: AsyncSession, company_id: UUID | str, current: Mapping[str, Any], declaration_of: Callable[[str], Awaitable[Mapping[str, Any]]]
) -> PriorYearDeficit | None:
  try:
    async with session.begin_nested():
      previous = await resolve_previous_fiscal_period(session, company_id, current)
      if previous is None:
        return None
      deficit = whole_kronor(amount_of((await declaration_of(previous["id"]))["ink2s"].get("7770")))
      return PriorYearDeficit(previous["name"], deficit) if deficit > 0 else None
  except Exception:
    # Safe to ignore: this only adds a reminder. A year the engine cannot read (no books, a foreign form) has no underskott
    # to remind about, and the declaration itself must not fail on it.
    return None


def prior_year_deficit_warning(hint: PriorYearDeficit) -> str:
  """The reminder, in the words the declaration and the tax proposal both use."""
  return (
    f"Förra räkenskapsåret ({hint.fiscal_period_name}) slutade med ett underskott på {hint.deficit} kr enligt dess deklaration i Fortknox, "
    + "men punkt 4.14a (outnyttjat underskott från föregående år) är 0 kr. Stämmer underskottet med slutskattebeskedet och har det inte "
    + "redan utnyttjats: ange det under skattemässiga justeringar i bokslutets steg Dispositioner, så sjunker överskottet och skatten."
  )
