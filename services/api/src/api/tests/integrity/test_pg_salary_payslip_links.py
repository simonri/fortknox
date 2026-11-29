"""Port of tests/pg/salary-payslip-links.pg.test.ts (20260703191000_salary_payslip_links, 5 cases): one live link per
(salary_run_id, employee_id), a unique token_hash, and a required expires_at.

- run: the two UNIQUE constraints and the NOT NULL expires_at.
- dropped (RLS, PLAN 4.1 step 4): 'table exists with RLS enabled' and 'has select/insert/update policies but no DELETE
  policy' assert relrowsecurity and pg_policies. Fortknox has neither; links are revoked (revoked_at), and no route
  deletes one (api.salary.payslips.links).
"""

import hashlib
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSERT_LINK = text("""
  INSERT INTO salary_payslip_links (id, company_id, salary_run_id, employee_id, user_id, token_hash, expires_at)
  VALUES (:id, :c, :run, :e, :u, :hash, now() + interval '90 days')
""")


async def _seed_run_and_employee(session: AsyncSession) -> dict[str, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  run_id, employee_id = uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date)
      VALUES (:id, :c, :u, 2026, 6, '2026-06-25')
    """),
    {"id": run_id, "c": company_id, "u": user_id},
  )
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Test', 'Testsson', 'enc-payload', '1234', '2026-01-01')
    """),
    {"id": employee_id, "c": company_id, "u": user_id},
  )
  return {"u": user_id, "c": company_id, "run": run_id, "e": employee_id}


def _token_hash(seed: str) -> str:
  return hashlib.sha256(seed.encode()).hexdigest()


async def _insert_link(session: AsyncSession, seed: dict[str, UUID], token_hash: str | None = None) -> UUID:
  link_id = uuid4()
  await session.execute(INSERT_LINK, {**seed, "id": link_id, "hash": token_hash or _token_hash(str(link_id))})
  return link_id


class TestSalaryPayslipLinksSchema:
  async def test_enforces_one_link_per_salary_run_and_employee(self, session: AsyncSession) -> None:
    seed = await _seed_run_and_employee(session)
    await _insert_link(session, seed)
    async with refused(session, "salary_payslip_links_salary_run_id_employee_id_key"):
      await _insert_link(session, seed)

  async def test_enforces_unique_token_hash_across_links(self, session: AsyncSession) -> None:
    a = await _seed_run_and_employee(session)
    b = await _seed_run_and_employee(session)
    shared = _token_hash("shared")
    await _insert_link(session, a, shared)
    async with refused(session, "salary_payslip_links_token_hash_key"):
      await _insert_link(session, b, shared)

  async def test_requires_expires_at(self, session: AsyncSession) -> None:
    seed = await _seed_run_and_employee(session)
    async with refused(session) as refusal:
      await session.execute(
        text("""
          INSERT INTO salary_payslip_links (id, company_id, salary_run_id, employee_id, user_id, token_hash, expires_at)
          VALUES (:id, :c, :run, :e, :u, :hash, NULL)
        """),
        {**seed, "id": uuid4(), "hash": _token_hash(str(uuid4()))},
      )
    assert refusal.sqlstate == "23502"
