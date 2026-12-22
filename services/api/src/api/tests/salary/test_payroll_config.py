"""Port of src/lib/salary/__tests__/payroll-config.test.ts (4 cases): loadPayrollConfig and the
SALARY_PAYROLL_CONFIG_MISSING error agents receive.

The TS answered a fixed maybeSingle() result; here the year row is a real salary_payroll_config row (copied from the
seeded 2026 row with the case's values), a missing year is one with no row, and a failed read is a renamed table.
"""

from datetime import UTC, datetime

import pytest
from api.accounts.ops import sqlstate
from api.common.errors import get_structured_error
from api.common.structured_errors import get_error_entry
from api.salary.payroll_config import PayrollConfigMissingError, load_payroll_config
from api.salary.rates_calendar import PAYROLL_RATES_DUE, required_years
from api.tests.salary.conftest import rename_table
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestLoadPayrollConfig:
  async def test_maps_the_year_row(self, session: AsyncSession) -> None:
    await session.execute(
      text(
        """
          INSERT INTO salary_payroll_config
          SELECT (jsonb_populate_record(NULL::salary_payroll_config, to_jsonb(c) || jsonb_build_object(
            'id', gen_random_uuid(), 'config_year', 2031, 'prisbasbelopp', 59200, 'bilforman_slr', 0.0255, 'avgifter_total', 0.3142))).*
          FROM salary_payroll_config c WHERE config_year = 2026
        """
      )
    )
    config = await load_payroll_config(session, 2031)
    assert config["configYear"] == 2031
    assert config["prisbasbelopp"] == 59200
    assert config["bilformanSlr"] == 0.0255
    assert config["avgifterTotal"] == 0.3142

  async def test_refuses_a_year_without_a_row_by_name(self, session: AsyncSession) -> None:
    with pytest.raises(PayrollConfigMissingError) as caught:
      await load_payroll_config(session, 2099)
    assert caught.value.code == "SALARY_PAYROLL_CONFIG_MISSING"
    assert caught.value.year == 2099

  async def test_every_required_year_has_its_row(self, session: AsyncSession) -> None:
    # The calendar tripwire of test_rates_calendar.py, for the figures that live in the database.
    for year in required_years(PAYROLL_RATES_DUE, datetime.now(UTC)):
      config = await load_payroll_config(session, year)
      parts = ("Alderspension", "Sjukforsakring", "Foraldraforsakring", "Efterlevandepension", "Arbetsmarknad", "Arbetsskada", "AllmanLoneavgift")
      assert round(sum(config[f"avgifter{part}"] for part in parts), 4) == config["avgifterTotal"]

  async def test_the_2027_figures(self, session: AsyncSession) -> None:
    config = await load_payroll_config(session, 2027)
    assert (config["prisbasbelopp"], config["inkomstbasbelopp"], config["statligSkattBrytpunkt"], config["bilformanSlr"]) == (59600, 86600, 678000, 0.0288)
    assert (config["maxPgi"], config["sgiCeiling"]) == (7.5 * config["inkomstbasbelopp"], 10 * config["prisbasbelopp"])

  async def test_propagates_a_failed_read_instead_of_calling_it_missing_rates(self, session: AsyncSession) -> None:
    await rename_table(session, "salary_payroll_config")
    with pytest.raises(DBAPIError) as caught:
      await load_payroll_config(session, 2026)
    assert not isinstance(caught.value, PayrollConfigMissingError)
    assert sqlstate(caught.value) == "42P01"


class TestSalaryPayrollConfigMissing:
  def test_reaches_agents_by_name_as_a_permanent_failure_with_the_registry_text(self) -> None:
    structured = get_structured_error(PayrollConfigMissingError(2027))
    entry = get_error_entry("SALARY_PAYROLL_CONFIG_MISSING")
    assert structured.code == "SALARY_PAYROLL_CONFIG_MISSING"
    assert structured.retryable is False
    assert entry is not None
    assert structured.message_sv == entry.message_sv
    assert "2027" in str(structured.message_en)
    assert isinstance(structured.remediation, dict) and structured.remediation.get("description")
