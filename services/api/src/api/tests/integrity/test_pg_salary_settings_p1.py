"""Port of tests/pg/salary-settings-p1.pg.test.ts (20260703190000_salary_settings_p1, 4 cases): the salary payment
settings on company_settings. preferred_payment_format defaults to 'pain001' (Bankgirot Lön is sunset during 2026) and
'bg_lb' stays a valid explicit choice; salary_pay_day defaults to 25 within CHECK 1-28; salary_default_bank is NULL or a
known bank key. All cases run.
"""

from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seed_settings(session: AsyncSession, **overrides: Any) -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  columns = "".join(f", {column}" for column in overrides)
  values = "".join(f", :{column}" for column in overrides)
  await session.execute(
    text(f"INSERT INTO company_settings (user_id, company_id{columns}) VALUES (:u, :c{values})"), {"u": user_id, "c": company_id, **overrides}
  )
  return company_id


async def _settings(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT preferred_payment_format, salary_pay_day, salary_default_bank FROM company_settings WHERE company_id = :c"), {"c": company_id}
  )
  return dict(row.mappings().one())


class TestSalarySettingsP1Schema:
  async def test_new_company_settings_rows_default_preferred_payment_format_to_pain001(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    assert await _settings(session, company_id) == {"preferred_payment_format": "pain001", "salary_pay_day": 25, "salary_default_bank": None}

  async def test_bg_lb_stays_a_valid_explicit_format(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session, preferred_payment_format="bg_lb")
    assert (await _settings(session, company_id))["preferred_payment_format"] == "bg_lb"

  async def test_salary_pay_day_accepts_1_to_28_and_rejects_out_of_range_values(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session, salary_pay_day=28)
    assert (await _settings(session, company_id))["salary_pay_day"] == 28

    for day in (0, 29):
      async with refused(session, "company_settings_salary_pay_day_check"):
        await _seed_settings(session, salary_pay_day=day)

  async def test_salary_default_bank_accepts_known_keys_and_null_and_rejects_unknown_values(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session, salary_default_bank="seb")
    assert (await _settings(session, company_id))["salary_default_bank"] == "seb"

    async with refused(session, "company_settings_salary_default_bank_check"):
      await _seed_settings(session, salary_default_bank="danske")
