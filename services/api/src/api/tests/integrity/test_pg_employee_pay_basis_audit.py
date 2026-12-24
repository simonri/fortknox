"""Port of tests/pg/employee-pay-basis-audit.pg.test.ts (20261101003400_employee_pay_basis_audit, accounted#30): who
changed an employee's pay basis, and when, lands in audit_log; the personnummer, bank account and contact details never
do; edits that leave the pay basis alone write nothing; the actor is resolved like write_audit_log.

Accounted's service-role request with an x-accounted-actor header is the API's own session context here (api.common.db.
DBContext names the person and the credential, see test_pg_audit_actor_from_request). A request that names nobody has an
empty context. behandlingshistorik_sources is reports' (a stub until reports.api.03), so its case is needs_stub."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.db import DBContext, sanctioned, set_session_context
from api.reports.behandlingshistorik import behandlingshistorik_sources
from api.tests.fixtures.payroll import insert_employee
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The keys of EMPLOYEE_PAY_FIELDS (src/lib/reports/behandlingshistorik.ts), whose labels reports.api.03 ports: every
# column the trigger logs has one there.
EMPLOYEE_PAY_FIELDS = {
  *("employment_type", "personnel_category", "employment_start", "employment_end", "employment_degree", "hours_per_week"),
  *("workdays_per_week", "salary_type", "monthly_salary", "hourly_rate", "tax_table_number", "tax_column", "is_sidoinkomst"),
  *("jamkning_percentage", "jamkning_valid_from", "jamkning_valid_to", "extra_tax_amount", "extra_tax_percentage"),
  *("f_skatt_status", "f_skatt_verified_at", "vacation_rule", "vacation_days_per_year", "vacation_days_saved"),
  *("vacation_pay_rate", "semestertillagg_rate", "housing_benefit_type", "vaxa_stod_eligible", "vaxa_stod_start", "vaxa_stod_end"),
  *("fora_fok_id", "fora_fok_start_date", "default_dimensions", "is_active"),
}
NEVER_LOGGED = {
  *("personnummer", "personnummer_last4", "clearing_number", "bank_account_number", "email", "phone", "address_line1"),
  *("postal_code", "city", "tax_municipality", "id", "company_id", "user_id", "specification_number", "created_at", "updated_at"),
}


@dataclass(frozen=True, slots=True)
class World:
  creator_id: UUID
  admin_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  employee_id: UUID


async def _company_with_employee(session: AsyncSession) -> World:
  """A company with its owner (the employee's creator) and an admin who did not create the employee."""
  seeded = await seed_company(session)
  admin_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, admin_id, "admin")
  async with session.begin_nested():
    employee_id = await insert_employee(
      session,
      seeded.company_id,
      seeded.user_id,
      personnummer="sealed-pnr-payload",
      monthly_salary=30000,
      clearing_number="8327",
      bank_account_number="9999999999",
      email="anstalld@example.test",
      city="Ort",
    )
  return World(seeded.user_id, admin_id, seeded.company_id, seeded.fiscal_period_id, employee_id)


async def _update(session: AsyncSession, employee_id: UUID, assignments: str, **params: Any) -> None:
  await step(session, text(f"UPDATE employees SET {assignments} WHERE id = :id"), {"id": employee_id, **params})


async def _audit_rows(session: AsyncSession, employee_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, user_id, actor_id, actor_type, actor_label, old_state, new_state FROM audit_log
       WHERE table_name = 'employees' AND record_id = :id ORDER BY created_at, xmin::text::bigint
    """),
    {"id": employee_id},
  )
  return [dict(row) for row in rows.mappings()]


async def _the_update(session: AsyncSession, employee_id: UUID) -> dict[str, Any]:
  [update] = [row for row in await _audit_rows(session, employee_id) if row["action"] == "UPDATE"]
  return update


def _actor(row: dict[str, Any]) -> tuple[Any, ...]:
  return row["user_id"], row["actor_id"], row["actor_type"], row["actor_label"]


class TestAuditEmployeePayBasis:
  async def test_logs_the_starting_pay_basis_and_the_name_on_insert_and_nothing_that_identifies_or_pays_out_to_the_person(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    [row] = await _audit_rows(session, w.employee_id)
    assert (row["action"], row["old_state"]) == ("INSERT", None)
    assert _actor(row) == (w.creator_id, w.creator_id, "user", None)
    state = row["new_state"]
    assert (state["first_name"], state["last_name"], state["monthly_salary"]) == ("Test", "Testsson", 30000)
    assert (state["employment_degree"], state["vacation_rule"]) == (100, "procentregeln")
    # Exactly the labelled pay basis plus the name.
    assert set(state) == EMPLOYEE_PAY_FIELDS | {"first_name", "last_name"}
    assert not NEVER_LOGGED & set(state)
    logged = json.dumps(row, default=str)
    assert not [secret for secret in ("sealed-pnr-payload", "9999999999", "anstalld@example") if secret in logged]
    assert "8327" not in json.dumps(state, default=str)

  async def test_a_signed_in_admin_raising_the_salary_is_logged_under_the_admin_old_and_new_not_under_the_creator(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    async with as_user(session, w.admin_id, w.company_id):
      await _update(session, w.employee_id, "monthly_salary = 32500, employment_degree = 80")
    update = await _the_update(session, w.employee_id)
    assert _actor(update) == (w.admin_id, w.admin_id, "user", None)
    assert (update["old_state"]["monthly_salary"], update["old_state"]["employment_degree"]) == (30000, 100)
    assert (update["new_state"]["monthly_salary"], update["new_state"]["employment_degree"]) == (32500, 80)
    assert not NEVER_LOGGED & (set(update["old_state"]) | set(update["new_state"]))
    assert w.creator_id != w.admin_id

  async def test_writes_nothing_when_only_the_bank_account_contact_details_personnummer_or_name_change(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    async with as_user(session, w.admin_id, w.company_id):
      await _update(
        session,
        w.employee_id,
        """bank_account_number = '1111111111', clearing_number = '6000', email = 'ny@example.test', phone = '0700000000',
           address_line1 = 'Gatan 1', postal_code = '11122', city = 'Annan ort', tax_municipality = 'Kommun',
           personnummer = 'resealed-pnr-payload', last_name = 'Annan'""",
      )
      # Setting a pay column to the value it already has is no change either.
      await _update(session, w.employee_id, "monthly_salary = 30000")
    assert [row["action"] for row in await _audit_rows(session, w.employee_id)] == ["INSERT"]

  async def test_a_soft_delete_is_logged_as_a_pay_basis_change(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    async with as_user(session, w.admin_id, w.company_id):
      await _update(session, w.employee_id, "is_active = false")
    update = await _the_update(session, w.employee_id)
    assert (update["old_state"]["is_active"], update["new_state"]["is_active"]) == (True, False)

  async def test_an_mcp_connector_changing_the_tax_table_for_an_admin_names_the_admin_and_the_connector(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    await set_session_context(session, DBContext(user_id=w.admin_id, actor_type="mcp_oauth", actor_label="Claude (Anthropic)"))
    await _update(session, w.employee_id, "tax_table_number = 34, tax_column = 1")
    update = await _the_update(session, w.employee_id)
    assert _actor(update) == (w.admin_id, w.admin_id, "mcp_oauth", "Claude (Anthropic)")
    assert update["new_state"]["tax_table_number"] == 34

  async def test_a_write_that_names_nobody_falls_back_to_the_row_user_id_as_write_audit_log_does(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    await set_session_context(session, DBContext())
    await _update(session, w.employee_id, "vacation_days_per_year = 30")
    update = await _the_update(session, w.employee_id)
    assert _actor(update) == (w.creator_id, w.creator_id, "user", None)
    assert (update["old_state"]["vacation_days_per_year"], update["new_state"]["vacation_days_per_year"]) == (25, 30)

  async def test_stays_out_of_the_sandbox_teardown(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    async with sanctioned(session, "gnubok.sandbox_cleanup"):
      await _update(session, w.employee_id, "monthly_salary = 1")
    assert [row["action"] for row in await _audit_rows(session, w.employee_id)] == ["INSERT"]

  @pytest.mark.needs_stub("api.reports.behandlingshistorik.behandlingshistorik_sources")
  async def test_behandlingshistorik_sources_hands_the_rows_to_the_report(self, session: AsyncSession) -> None:
    w = await _company_with_employee(session)
    await _update(session, w.employee_id, "monthly_salary = :salary", salary=Decimal(31000))
    now = datetime.now(UTC)
    async with as_user(session, w.creator_id, w.company_id):
      sources = await behandlingshistorik_sources(
        session, w.company_id, w.fiscal_period_id, now - timedelta(hours=1), now + timedelta(hours=1), fiscal_year=False
      )
    rows = [row for row in sources["audit"] if row["table_name"] == "employees" and str(row["record_id"]) == str(w.employee_id)]
    assert sorted(row["action"] for row in rows) == ["INSERT", "UPDATE"]
