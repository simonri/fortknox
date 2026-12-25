"""What the INK2 declaration reads of the company, its räkenskapsår and its chart."""

from sqlalchemy import text

from api.tax.declaration_repository import DeclarationRepository


class Ink2Repository(DeclarationRepository):
  async def saved_sru_codes(self) -> dict[str, str | None]:
    result = await self.session.execute(
      text("SELECT account_number, sru_code FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY account_number"), {"c": self.company_id}
    )
    return {row.account_number: row.sru_code for row in result}

  async def tax_year_spans(self) -> list[tuple[str, str]]:
    """Every räkenskapsår as (first day, last day), ISO dates."""
    result = await self.session.execute(text("SELECT period_start, period_end FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)"), {"c": self.company_id})
    return [(row.period_start.isoformat(), row.period_end.isoformat()) for row in result]
