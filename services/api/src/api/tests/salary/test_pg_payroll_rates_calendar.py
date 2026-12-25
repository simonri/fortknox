"""Port of tests/pg/payroll-rates-calendar.pg.test.ts: the calendar tripwire for salary_payroll_config, against the
schema the migrations build.

Payroll refuses a payment year without a row (SALARY_PAYROLL_CONFIG_MISSING), so once PAYROLL_RATES_DUE has passed the
next year's row must already ship as a migration: this fails CI until it does, instead of a customer finding out on
January's payroll. When it fails, write next year's row from the official sources in a new revision; never copy last
year's values forward.
"""

from datetime import UTC, datetime

import pytest
from api.salary.rates_calendar import PAYROLL_RATES_DUE, required_years
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestSalaryPayrollConfigCalendar:
  async def test_has_a_row_for_every_year_payroll_can_be_calculated_in_today(self, session: AsyncSession) -> None:
    seeded = set((await session.execute(text("SELECT config_year FROM salary_payroll_config"))).scalars())
    for year in required_years(PAYROLL_RATES_DUE, datetime.now(UTC)):
      assert year in seeded, f"salary_payroll_config has no row for {year}"
