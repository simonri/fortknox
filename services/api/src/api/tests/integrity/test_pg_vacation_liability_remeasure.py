"""Port of tests/pg/vacation-liability-remeasure.pg.test.ts (20261027213121, semesterlöneskuld remeasurement, 4 cases):

- company_settings.salary_vacation_liability_method defaults to 'accrual' (every existing company books as before) and
  accepts only 'accrual' and 'remeasure';
- salary_calculation_policy accepts vacation_day_value at either value and still refuses an unknown value;
- vacation_liability_remeasurements: one row per run, kind and run go together, and members of the company read and
  write their own rows only. RLS did the latter; here the CompanyScoped hook does (api.companies.scoping.company_scope).

Dropped under PLAN 4.1 step 4: the 'nobody deletes one' half of the member case (no DELETE grant for authenticated; no
roles or grants in Fortknox, and no delete path for the table exists)."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.salary import VacationLiabilityRemeasurement, VacationLiabilityRemeasurementKind
from api.tests.fixtures.payroll import insert_salary_run
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REPORT = {"as_of_date": "2026-10-25", "rows": []}


async def _seed_settings(session: AsyncSession) -> UUID:
  s = await seed_company(session)
  await session.execute(text("INSERT INTO company_settings (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), {"c": s.company_id})
  return s.company_id


async def _set_method(session: AsyncSession, company_id: UUID, method: str) -> None:
  await session.execute(text("UPDATE company_settings SET salary_vacation_liability_method = :m WHERE company_id = :c"), {"m": method, "c": company_id})


async def _set_policy(session: AsyncSession, company_id: UUID, policy: dict[str, str]) -> None:
  await session.execute(
    text("UPDATE company_settings SET salary_calculation_policy = CAST(:p AS jsonb) WHERE company_id = :c"),
    {"p": json.dumps(policy), "c": company_id},
  )


async def _method(session: AsyncSession, company_id: UUID) -> str:
  return await scalar(session, "SELECT salary_vacation_liability_method FROM company_settings WHERE company_id = :c", c=company_id)


async def _policy(session: AsyncSession, company_id: UUID) -> Any:
  return await scalar(session, "SELECT salary_calculation_policy FROM company_settings WHERE company_id = :c", c=company_id)


async def _insert(session: AsyncSession, company_id: UUID, kind: str, salary_run_id: UUID | None) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO vacation_liability_remeasurements (id, company_id, as_of_date, kind, salary_run_id, report)
      VALUES (:id, :c, '2026-10-25', :kind, :run, CAST(:report AS jsonb))
    """),
    {"id": row_id, "c": company_id, "kind": kind, "run": salary_run_id, "report": json.dumps(REPORT)},
  )
  return row_id


def _standalone(company_id: UUID, as_of_date: date) -> VacationLiabilityRemeasurement:
  return VacationLiabilityRemeasurement(company_id=company_id, as_of_date=as_of_date, kind=VacationLiabilityRemeasurementKind.STANDALONE, report=REPORT)


async def _visible(session: AsyncSession, row_id: UUID) -> int:
  statement = select(func.count()).select_from(VacationLiabilityRemeasurement).where(VacationLiabilityRemeasurement.id == row_id)
  return (await session.execute(statement)).scalar_one()


class TestSalaryVacationLiabilityMethod:
  async def test_defaults_to_accrual_and_accepts_only_accrual_and_remeasure(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    assert await _method(session, company_id) == "accrual"
    await _set_method(session, company_id, "remeasure")
    async with refused(session) as refusal:
      await _set_method(session, company_id, "true_up")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "company_settings_salary_vacation_liability_method_check")
    assert await _method(session, company_id) == "remeasure"


class TestVacationDayValuePolicy:
  async def test_accepts_either_value_beside_the_other_conventions_and_refuses_another(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    for accepted in ({"vacation_day_value": "daily_divisor"}, {"vacation_day_value": "percent_4_6", "sick_rate": "annual_hourly"}):
      await _set_policy(session, company_id, accepted)
      assert await _policy(session, company_id) == accepted
    for unknown in ({"vacation_day_value": "percent_5"}, {"vacation_day_value": "percent_4_6", "unknown": "x"}):
      async with refused(session) as refusal:
        await _set_policy(session, company_id, unknown)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "company_settings_salary_calculation_policy_check"), unknown


class TestVacationLiabilityRemeasurements:
  async def test_keeps_one_row_per_run_and_a_run_row_names_its_run(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    run_id = await insert_salary_run(session, s.company_id, s.user_id)
    await _insert(session, s.company_id, "salary_run", run_id)
    await _insert(session, s.company_id, "standalone", None)
    for kind, salary_run_id, sqlstate, constraint in (
      ("salary_run", run_id, "23505", "vacation_liability_remeasurements_run_unique"),
      ("salary_run", None, "23514", "vacation_liability_remeasurements_run_kind"),
      ("standalone", run_id, "23514", "vacation_liability_remeasurements_run_kind"),
      ("true_up", None, "23514", "vacation_liability_remeasurements_kind_check"),
    ):
      async with refused(session) as refusal:
        await _insert(session, s.company_id, kind, salary_run_id)
      assert (refusal.sqlstate, refusal.constraint) == (sqlstate, constraint), (kind, salary_run_id)

  async def test_a_member_writes_and_reads_their_companys_rows_never_another_companys(self, session: AsyncSession) -> None:
    own = await seed_company(session)
    other = await seed_company(session)
    row_id = await _insert(session, own.company_id, "standalone", None)

    async with company_scope(session, own.user_id, own.company_id):
      written = _standalone(own.company_id, date(2026, 11, 30))
      session.add(written)
      await session.flush()
      assert await _visible(session, written.id) == 1
      assert await _visible(session, row_id) == 1

    async with company_scope(session, other.user_id, other.company_id):
      assert await _visible(session, row_id) == 0
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(_standalone(own.company_id, date(2026, 10, 31)))
          await session.flush()

    assert await scalar(session, "SELECT count(*) FROM vacation_liability_remeasurements WHERE company_id = :c", c=own.company_id) == 2
