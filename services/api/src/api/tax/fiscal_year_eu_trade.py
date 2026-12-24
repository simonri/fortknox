"""The räkenskapsår whose books show trade with other EU countries, for the helårsmoms due date (the read of
src/lib/tax/fiscal-year-eu-trade.ts the VAT filing record needs), ported ahead of tax.api.04 by vat.api.01
(docs/port/DECISIONS.md, stubs/vat.csv). tax.api.04 adds the nightly pass's half and closes the row.

The nightly pass answers from the books whether a helårsmoms period had EU trade and writes each period it read to
vat_eu_trade_fiscal_years; the generator, the repair job's detection and the filing record read only the periods recorded
with EU trade, so they agree with each other and none of them reads the books."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.vat import VatEuTradeFiscalYear


async def read_recorded_eu_trade_years(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """readRecordedEuTradeYears for one company: its periods recorded with EU trade, as fiscal_year_end_key keys. The TS's
  `available: false` (code deployed before the table's migration) cannot happen here: the schema ships with the code."""
  statement = (
    select(VatEuTradeFiscalYear.fiscal_year_end)
    .where(VatEuTradeFiscalYear.company_id == UUID(str(company_id)), VatEuTradeFiscalYear.has_eu_trade.is_(True))
    .order_by(VatEuTradeFiscalYear.fiscal_year_end)
  )
  return list((await session.execute(statement)).scalars())
