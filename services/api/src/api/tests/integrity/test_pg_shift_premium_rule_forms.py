"""Port of tests/pg/shift-premium-rule-forms.pg.test.ts: Accounted migration 20261027213119_shift_premium_rule_forms.
The amount form CHECK (exactly the field of the chosen form), the validity order, the provenance pair on
salary_line_items, and the NO ACTION back-link that makes the shift premium rules service switch a used rule off
instead of deleting it.
"""

import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Seed:
  def __init__(self, company_id: UUID, sre_id: UUID) -> None:
    self.company_id = company_id
    self.sre_id = sre_id


async def seed(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  employee_id, run_id, sre_id = uuid4(), uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Test', 'Testsson', 'enc-payload', '0000', '2026-01-01')
    """),
    {"id": employee_id, "c": s.company_id, "u": s.user_id},
  )
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 4, '2026-04-25', 'draft')
    """),
    {"id": run_id, "c": s.company_id, "u": s.user_id},
  )
  await session.execute(
    text("""
      INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, salary_type, monthly_salary, employment_degree)
      VALUES (:id, :r, :e, :c, 'monthly', 40000, 100)
    """),
    {"id": sre_id, "r": run_id, "e": employee_id, "c": s.company_id},
  )
  return Seed(s.company_id, sre_id)


async def insert_rule(session: AsyncSession, company_id: UUID, fields: dict[str, Any]) -> UUID:
  rule_id = uuid4()
  values: dict[str, Any] = {
    "id": rule_id,
    "company_id": company_id,
    "name": "OB kväll",
    "day_of_week": [1, 2, 3, 4, 5],
    "start_time": "18:00",
    "end_time": "06:00",
    "item_type": "ob_weekday_evening",
    **fields,
  }
  casts = {"start_time": "time", "end_time": "time", "valid_from": "date", "valid_to": "date"}
  placeholders = ", ".join(f"CAST(CAST(:{k} AS text) AS {casts[k]})" if k in casts else f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO shift_premium_rules ({', '.join(values)}) VALUES ({placeholders})"), values)
  return rule_id


class TestShiftPremiumRulesAmountForms:
  async def test_keeps_percent_of_hourly_as_the_default_form_so_an_existing_style_insert_still_works(self, session: AsyncSession) -> None:
    s = await seed(session)
    rule_id = await insert_rule(session, s.company_id, {"premium_percent": 50})
    row = (await session.execute(text("SELECT amount_form, valid_from FROM shift_premium_rules WHERE id = :id"), {"id": rule_id})).one()
    assert tuple(row) == ("percent_of_hourly", None)

  async def test_accepts_exactly_the_field_of_each_form(self, session: AsyncSession) -> None:
    s = await seed(session)
    await insert_rule(session, s.company_id, {"amount_form": "percent_of_hourly", "premium_percent": 50, "hourly_divisor": 166})
    await insert_rule(session, s.company_id, {"amount_form": "monthly_divisor", "monthly_divisor": 480, "valid_from": "2025-04-01"})
    await insert_rule(
      session, s.company_id, {"amount_form": "sek_per_hour", "sek_per_hour": Decimal("27.59"), "valid_from": "2026-04-01", "valid_to": "2027-03-31"}
    )

  @pytest.mark.parametrize(
    ("label", "fields"),
    [
      ("a divisor rule that also carries a percent", {"amount_form": "monthly_divisor", "monthly_divisor": 480, "premium_percent": 50}),
      ("a divisor rule without its divisor", {"amount_form": "monthly_divisor"}),
      ("a fixed-amount rule with an hourly divisor", {"amount_form": "sek_per_hour", "sek_per_hour": 20, "hourly_divisor": 166}),
      ("a percent rule without its percent", {"amount_form": "percent_of_hourly"}),
      ("an unknown form", {"amount_form": "per_shift", "premium_percent": 50}),
      ("a divisor below 1", {"amount_form": "monthly_divisor", "monthly_divisor": Decimal("0.5")}),
      ("a negative fixed amount", {"amount_form": "sek_per_hour", "sek_per_hour": -1}),
      ("a validity that ends before it starts", {"premium_percent": 50, "valid_from": "2026-04-01", "valid_to": "2026-03-31"}),
    ],
  )
  async def test_refuses(self, session: AsyncSession, label: str, fields: dict[str, Any]) -> None:
    s = await seed(session)
    async with refused(session) as refusal:
      await insert_rule(session, s.company_id, fields)
    assert refusal.sqlstate == "23514", label


async def premium_line(session: AsyncSession, s: Seed, *, item_type: str, rule_id: UUID | None, basis: Any) -> None:
  await session.execute(
    text("""
      INSERT INTO salary_line_items
        (id, salary_run_employee_id, company_id, item_type, description, quantity, amount, source_premium_rule_id, premium_basis)
      VALUES (:id, :sre, :c, :t, 'OB kväll (2026-04-07, 3 h)', 3, 250, :rule, CAST(:basis AS jsonb))
    """),
    {"id": uuid4(), "sre": s.sre_id, "c": s.company_id, "t": item_type, "rule": rule_id, "basis": None if basis is None else json.dumps(basis)},
  )


class TestSalaryLineItemsPremiumProvenance:
  async def test_stores_the_rule_and_its_frozen_basis_on_a_derived_premium_line(self, session: AsyncSession) -> None:
    s = await seed(session)
    rule_id = await insert_rule(session, s.company_id, {"amount_form": "monthly_divisor", "monthly_divisor": 480})
    await premium_line(session, s, item_type="ob_weekday_evening", rule_id=rule_id, basis={"v": 1, "rule_id": str(rule_id), "monthly_divisor": 480})

  async def test_refuses_half_the_pair_and_provenance_on_a_type_the_engine_does_not_derive(self, session: AsyncSession) -> None:
    s = await seed(session)
    rule_id = await insert_rule(session, s.company_id, {"premium_percent": 50})
    for item_type, rule, basis in (("ob_weekday_evening", rule_id, None), ("ob_weekday_evening", None, {"v": 1}), ("bonus", rule_id, {"v": 1})):
      async with refused(session) as refusal:
        await premium_line(session, s, item_type=item_type, rule_id=rule, basis=basis)
      assert refusal.sqlstate == "23514"

  async def test_refuses_to_delete_a_rule_a_line_derives_from_no_action_and_still_deletes_an_unused_one(self, session: AsyncSession) -> None:
    s = await seed(session)
    used = await insert_rule(session, s.company_id, {"premium_percent": 50})
    unused = await insert_rule(session, s.company_id, {"premium_percent": 70})
    await premium_line(session, s, item_type="ob_weekday_evening", rule_id=used, basis={"v": 1, "rule_id": str(used)})

    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM shift_premium_rules WHERE id = :id"), {"id": used})
    assert refusal.sqlstate == "23503"
    # The service's fallback: switch it off.
    off = await session.execute(text("UPDATE shift_premium_rules SET is_active = false WHERE id = :id"), {"id": used})
    assert off.rowcount == 1  # type: ignore[attr-defined]

    deleted = await session.execute(text("DELETE FROM shift_premium_rules WHERE id = :id"), {"id": unused})
    assert deleted.rowcount == 1  # type: ignore[attr-defined]

    rows = (
      await session.execute(
        text("""
          SELECT confdeltype::text FROM pg_constraint
           WHERE conrelid = 'public.salary_line_items'::regclass
             AND conname = 'salary_line_items_source_premium_rule_id_fkey'
        """)
      )
    ).all()
    assert [tuple(r) for r in rows] == [("a",)]
