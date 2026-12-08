"""Port of tests/pg/correct-company-entity-type.pg.test.ts (20261002200200_correct_company_entity_type.sql): an owner
can correct the legal form of a company whose books are empty; the seeded chart follows the new form; everything else
fails closed with a code. The RPC is python_service (api.companies.entity_type_change, tenancy.api.01).

The budget case (accounted#134) was ported early by tenancy.delta.01 with the RPC's +2 lines; the other ten cases by
tenancy.tests.02. Accounted ran the RPC inside withUserContext; here the caller's id is the function's user_id.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.companies.entity_type_change import correct_company_entity_type
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_draft_journal_entry, insert_fiscal_period, insert_user
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seeded_account(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_system_account)
      VALUES (:u, :c, '3001', 'Försäljning inom Sverige, 25 % moms', 3, 'revenue', 'credit', true)
    """),
    {"u": user_id, "c": company_id},
  )


class TestBudgetAmountsBlockTheCorrection:
  async def test_refuses_while_a_budget_has_amounts_on_the_chart_that_would_be_replaced(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, entity_type="aktiebolag")
    await _seeded_account(session, company_id, user.id)
    fiscal_period_id = (
      await session.execute(
        text("""
          INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end)
          VALUES (:u, :c, '2026', '2026-01-01', '2026-12-31') RETURNING id
        """),
        {"u": user.id, "c": company_id},
      )
    ).scalar_one()
    budget_id = (
      await session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :f, 'Budget 2026') RETURNING id"),
        {"c": company_id, "u": user.id, "f": fiscal_period_id},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, '3001', '2026-01-01', 100)"),
      {"b": budget_id, "c": company_id},
    )

    result = await correct_company_entity_type(session, user.id, company_id, "ekonomisk_forening")

    assert result == {"ok": False, "code": "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS", "configured_references": 1}
    entity_type = (await session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()
    assert entity_type == "aktiebolag"
    lines = (await session.execute(text("SELECT count(*) FROM budget_lines WHERE budget_id = :b"), {"b": budget_id})).scalar_one()
    assert lines == 1


@dataclass(frozen=True, slots=True)
class Owned:
  owner_id: UUID
  company_id: UUID


async def seeded_company(session: AsyncSession, entity_type: str = "aktiebolag") -> Owned:
  owner_id = await insert_user(session)
  company_id = await insert_company(session, owner_id, entity_type=entity_type, name="Testföreningen")
  await insert_company_member(session, company_id, owner_id, "owner")
  await seed_chart_of_accounts(session, company_id, entity_type)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, entity_type)
      VALUES (:c, :u, 'Testföreningen', :e)
      ON CONFLICT (company_id) DO UPDATE SET entity_type = EXCLUDED.entity_type
    """),
    {"c": company_id, "u": owner_id, "e": entity_type},
  )
  return Owned(owner_id, company_id)


async def account_numbers(session: AsyncSession, company_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"), {"c": company_id})
  return [r[0] for r in rows]


async def latest_companies_audit(session: AsyncSession, company_id: UUID) -> Any:
  return (
    await session.execute(
      text("""
        SELECT old_state, new_state FROM audit_log
         WHERE company_id = :c AND table_name = 'companies' AND action = 'UPDATE'
         ORDER BY created_at DESC LIMIT 1
      """),
      {"c": company_id},
    )
  ).one_or_none()


async def correct(session: AsyncSession, user_id: UUID, company_id: UUID, target: str, framework: str | None = None) -> dict[str, Any]:
  result = await correct_company_entity_type(session, user_id, company_id, target, framework)
  after = (
    await session.execute(
      text("""
        SELECT c.entity_type, s.entity_type AS settings_type, c.accounting_framework
          FROM companies c LEFT JOIN company_settings s ON s.company_id = c.id
         WHERE c.id = :c
      """),
      {"c": company_id},
    )
  ).one()
  return {"result": result, "after": after, "accounts": await account_numbers(session, company_id), "audit": await latest_companies_audit(session, company_id)}


class TestEmptyBooks:
  async def test_writes_the_framework_in_the_same_transaction_as_the_legal_form(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": o.company_id})

    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening", "k2")

    assert out["result"]["ok"] is True
    assert out["result"]["changed"] is True
    assert (out["after"].entity_type, out["after"].accounting_framework) == ("ekonomisk_forening", "k2")
    # The behandlingshistorik shows the framework change next to the form.
    assert out["audit"].old_state == {"entity_type": "aktiebolag", "accounting_framework": "k3"}
    assert out["audit"].new_state["entity_type"] == "ekonomisk_forening"
    assert out["audit"].new_state["accounting_framework"] == "k2"

  async def test_lets_the_owner_turn_a_misclassified_aktiebolag_into_an_ekonomisk_forening_and_reseeds_the_chart(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    assert {"2081", "2893"} <= set(await account_numbers(session, o.company_id))

    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")

    assert out["result"]["ok"] is True
    assert out["result"]["changed"] is True
    assert out["result"]["previous_entity_type"] == "aktiebolag"
    assert (out["after"].entity_type, out["after"].settings_type) == ("ekonomisk_forening", "ekonomisk_forening")
    assert {"2083", "2084", "2086", "2091", "2099", "2890", "3901"} <= set(out["accounts"])
    assert "2081" not in out["accounts"]
    assert "2893" not in out["accounts"]
    assert out["audit"].old_state["entity_type"] == "aktiebolag"
    assert out["audit"].new_state["entity_type"] == "ekonomisk_forening"

  async def test_is_a_no_op_when_the_form_already_matches(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "ekonomisk_forening")
    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")
    assert out["result"]["ok"] is True
    assert out["result"]["changed"] is False

  async def test_rejects_an_unsupported_target_form(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    out = await correct(session, o.owner_id, o.company_id, "handelsbolag")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_UNSUPPORTED"}
    assert out["after"].entity_type == "aktiebolag"


class TestFailsClosed:
  async def test_refuses_a_non_owner_member(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    member_id = await insert_user(session)
    await insert_company_member(session, o.company_id, member_id, "admin")
    out = await correct(session, member_id, o.company_id, "ekonomisk_forening")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_FORBIDDEN"}
    assert out["after"].entity_type == "aktiebolag"

  async def test_refuses_an_outsider(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    outsider_id = await insert_user(session)
    out = await correct(session, outsider_id, o.company_id, "ekonomisk_forening")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_NOT_FOUND"}

  async def test_refuses_once_a_journal_entry_exists_whatever_its_status(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    period_id = await insert_fiscal_period(session, o.owner_id, o.company_id)
    await insert_draft_journal_entry(session, Seeded(o.owner_id, o.company_id, period_id))
    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")
    assert out["result"]["ok"] is False
    assert out["result"]["code"] == "ENTITY_TYPE_CHANGE_BOOKS_NOT_EMPTY"
    assert out["result"]["journal_entries"] == 1
    assert out["after"].entity_type == "aktiebolag"
    assert "2081" in out["accounts"]

  async def test_refuses_when_a_mapping_rule_references_the_chart_that_would_be_replaced(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    await session.execute(
      text("""
        INSERT INTO mapping_rules (user_id, company_id, rule_name, rule_type, debit_account, credit_account)
        VALUES (:u, :c, 'Bankavgift', 'merchant_name', '6570', '1930')
      """),
      {"u": o.owner_id, "c": o.company_id},
    )
    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS", "configured_references": 1}
    assert out["after"].entity_type == "aktiebolag"

  async def test_refuses_when_a_learned_categorization_template_references_the_chart(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    await session.execute(
      text("""
        INSERT INTO categorization_templates (user_id, company_id, counterparty_name, debit_account, credit_account)
        VALUES (:u, :c, 'aktieagarlan', '1930', '2893')
      """),
      {"u": o.owner_id, "c": o.company_id},
    )
    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS", "configured_references": 1}
    assert out["after"].entity_type == "aktiebolag"
    assert "2893" in out["accounts"]

  async def test_refuses_when_a_user_created_account_would_be_discarded(self, session: AsyncSession) -> None:
    o = await seeded_company(session, "aktiebolag")
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type,
                                       normal_balance, plan_type, is_system_account)
        VALUES (:u, :c, '1931', 'Extra bankkonto', 1, '19', 'asset', 'debit', 'k1', false)
      """),
      {"u": o.owner_id, "c": o.company_id},
    )
    out = await correct(session, o.owner_id, o.company_id, "ekonomisk_forening")
    assert out["result"] == {"ok": False, "code": "ENTITY_TYPE_CHANGE_CUSTOM_ACCOUNTS", "custom_accounts": 1}
    assert out["after"].entity_type == "aktiebolag"
