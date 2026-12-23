"""Port of tests/pg/development-expenditure-model.pg.test.ts: the K3 18.7 model for internally generated intangible
assets and its behandlingshistorik (migration 20261031200701_development_expenditure_model.sql, BFL 5 kap. 11 §,
BFNAR 2013:2 punkt 9.16).

Run against the kept schema: the audit_development_expenditure_model trigger records a write that bypasses the RPC and
nothing for an unchanged value; assets.own_development defaults to false and the assets_own_development_account CHECK
keeps it on 101x; audit_asset_own_development records a mark changed by a plain update with the asset's creator.

set_asset_own_development is assets' (api.assets.service). set_development_expenditure_model is a python_service RPC not
ported yet, so its cases are needs_stub on api.closing.development_model (closing.api.11 development-model.ts).
A signed-in caller (withUserContext) is the session's user context (company_scope); the TS's service-role door is a
call with no user context that names the user.
"""

from collections.abc import Awaitable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.assets.service import set_asset_own_development
from api.closing.development_model import set_development_expenditure_model
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_fiscal_period, insert_user, refused, scalar, seed_company, step
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SET_MODEL = "api.closing.development_model.set_development_expenditure_model"


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def refusal_of(session: AsyncSession, call: Awaitable[Any]) -> tuple[str | None, str]:
  """The call must fail; it runs in a savepoint. Answers the SQLSTATE (the port's own refusal carries the SQL's
  ERRCODE as sqlstate or code) and the message."""
  try:
    async with session.begin_nested():
      await call
  except DBAPIError as e:
    cause = e.orig.__cause__ if e.orig is not None else None
    return getattr(cause, "sqlstate", None), str(cause or e)
  except Exception as e:
    return getattr(e, "sqlstate", None) or getattr(e, "code", None), str(e)
  raise AssertionError("expected the call to be refused")


async def elect_k3(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=company_id)
  async with session.begin_nested():
    updated = await session.execute(text("UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p"), {"p": fiscal_period_id})
  assert updated.rowcount == 1  # type: ignore[attr-defined]


async def k3_company(session: AsyncSession) -> Seeded:
  seed = await seed_company(session)
  await elect_k3(session, seed.company_id, seed.fiscal_period_id)
  return seed


async def k3_next_year(session: AsyncSession) -> tuple[Seeded, UUID]:
  """2026 still K2 and open, 2027 elected K3: the company column says K3."""
  seed = await seed_company(session)
  y2027 = await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  await elect_k3(session, seed.company_id, y2027)
  return seed, y2027


async def model_audit(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT user_id, actor_type, actor_label, old_state, new_state
        FROM audit_log
       WHERE company_id = :c AND table_name = 'companies' AND new_state ? 'development_expenditure_model'
       ORDER BY created_at, id
    """),
    {"c": company_id},
  )
  return [dict(row) for row in rows.mappings()]


async def insert_intangible(session: AsyncSession, seed: Seeded, account: str, own: bool | None = None, acquired: date = date(2026, 3, 1)) -> UUID:
  asset_id = uuid4()
  own_column, own_value = ("", "") if own is None else (", own_development", ", :own")
  await run(
    session,
    f"""
    INSERT INTO assets (
      id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
      useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account,
      bas_expense_account{own_column}
    ) VALUES (:id, :u, :c, 'Plattform', 'immaterial', :acquired, 100000, 0, 60, 'linear',
              :account, :accumulated, '7810'{own_value})
    """,
    id=asset_id,
    u=seed.user_id,
    c=seed.company_id,
    acquired=acquired,
    account=account,
    accumulated="1099" if account == "1090" else "1019",
    own=own,
  )
  return asset_id


async def own_development(session: AsyncSession, asset_id: UUID) -> bool:
  return await scalar(session, "SELECT own_development FROM assets WHERE id = :id", id=asset_id)


async def mark_audit(session: AsyncSession, asset_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT user_id, actor_type, old_state, new_state FROM audit_log
       WHERE table_name = 'assets' AND record_id = :id AND new_state ? 'own_development'
       ORDER BY created_at, id
    """),
    {"id": asset_id},
  )
  return [dict(row) for row in rows.mappings()]


async def capitalising(session: AsyncSession) -> Seeded:
  seed = await k3_company(session)
  await run(session, "UPDATE companies SET development_expenditure_model = 'capitalise' WHERE id = :c", c=seed.company_id)
  return seed


class TestSetDevelopmentExpenditureModel:
  @pytest.mark.needs_stub(SET_MODEL)
  async def test_sets_the_model_for_the_owner_and_records_who_changed_it_from_what(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    async with company_scope(session, seed.user_id, seed.company_id):
      assert await set_development_expenditure_model(session, seed.company_id, "capitalise", None, "user", None) == "capitalise"
    assert await scalar(session, "SELECT development_expenditure_model FROM companies WHERE id = :c", c=seed.company_id) == "capitalise"
    assert await model_audit(session, seed.company_id) == [
      {
        "user_id": seed.user_id,
        "actor_type": "user",
        "actor_label": None,
        "old_state": {"development_expenditure_model": None},
        "new_state": {"development_expenditure_model": "capitalise"},
      }
    ]

  @pytest.mark.needs_stub(SET_MODEL)
  async def test_refuses_a_member_who_is_not_an_owner_or_admin_and_a_k2_company(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    member = await insert_user(session)
    await insert_company_member(session, seed.company_id, member, "member")
    async with company_scope(session, member, seed.company_id):
      code, _ = await refusal_of(session, set_development_expenditure_model(session, seed.company_id, "capitalise"))
    assert code == "42501"

    k2 = await seed_company(session)
    async with company_scope(session, k2.user_id, k2.company_id):
      code, message = await refusal_of(session, set_development_expenditure_model(session, k2.company_id, "capitalise"))
    assert code == "PT409"
    assert "DEVELOPMENT_MODEL_REFUSED" in message

  @pytest.mark.needs_stub(SET_MODEL)
  async def test_records_the_named_user_and_the_credential_for_a_service_role_door(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    await set_development_expenditure_model(session, seed.company_id, "expense", seed.user_id, "mcp_oauth", "Claude")
    assert await model_audit(session, seed.company_id) == [
      {
        "user_id": seed.user_id,
        "actor_type": "mcp_oauth",
        "actor_label": "Claude",
        "old_state": {"development_expenditure_model": None},
        "new_state": {"development_expenditure_model": "expense"},
      }
    ]

  async def test_records_a_write_that_bypasses_the_rpc_and_nothing_when_the_value_stands(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    await run(session, "UPDATE companies SET development_expenditure_model = 'capitalise' WHERE id = :c", c=seed.company_id)
    await run(session, "UPDATE companies SET development_expenditure_model = 'capitalise', name = 'Nytt namn AB' WHERE id = :c", c=seed.company_id)
    rows = await model_audit(session, seed.company_id)
    assert [(r["old_state"]["development_expenditure_model"], r["new_state"]["development_expenditure_model"]) for r in rows] == [(None, "capitalise")]


class TestAssetsOwnDevelopment:
  async def test_is_false_unless_the_register_says_so_and_only_ever_on_101x(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    # A row the old default put on 1010 is not presumed to be own development.
    assert await own_development(session, await insert_intangible(session, seed, "1010")) is False
    assert await own_development(session, await insert_intangible(session, seed, "1012", True)) is True
    async with refused(session, "assets_own_development_account") as refusal:
      await insert_intangible(session, seed, "1090", True)
    assert refusal.sqlstate == "23514"


class TestSetAssetOwnDevelopment:
  async def test_marks_an_asset_already_on_1010_for_the_owner_and_records_who_did_it(self, session: AsyncSession) -> None:
    seed = await capitalising(session)
    asset_id = await insert_intangible(session, seed, "1010")
    # withUserContext rolled its transaction back: the owner's mark runs in a savepoint that is rolled back.
    savepoint = await session.begin_nested()
    async with company_scope(session, seed.user_id, seed.company_id):
      assert await set_asset_own_development(session, seed.company_id, asset_id, True) is True
    await savepoint.rollback()
    # Mark again as the service role, naming the user.
    other = await insert_user(session)
    await insert_company_member(session, seed.company_id, other, "admin")
    await set_asset_own_development(session, seed.company_id, asset_id, True, other, "mcp_oauth", "Claude")
    # The named actor is the mark's alone.
    assert await scalar(session, "SELECT app.current_user_id()") is None
    assert await scalar(session, "SELECT app.actor_label()") is None
    assert await own_development(session, asset_id) is True
    audit = await mark_audit(session, asset_id)
    assert len(audit) == 1
    assert (audit[0]["user_id"], audit[0]["actor_type"]) == (other, "mcp_oauth")
    assert audit[0]["old_state"]["own_development"] is False
    assert audit[0]["new_state"]["own_development"] is True

  async def test_refuses_a_viewer_an_asset_off_1010_1019_and_the_kostnadsforingsmodell(self, session: AsyncSession) -> None:
    seed = await capitalising(session)
    asset_id = await insert_intangible(session, seed, "1010")
    viewer = await insert_user(session)
    await insert_company_member(session, seed.company_id, viewer, "viewer")
    async with company_scope(session, viewer, seed.company_id):
      code, _ = await refusal_of(session, set_asset_own_development(session, seed.company_id, asset_id, True))
    assert code == "42501"

    licence = await insert_intangible(session, seed, "1090")
    _, message = await refusal_of(session, set_asset_own_development(session, seed.company_id, licence, True, seed.user_id))
    assert "OWN_DEVELOPMENT_ACCOUNT" in message

    await run(session, "UPDATE companies SET development_expenditure_model = 'expense' WHERE id = :c", c=seed.company_id)
    _, message = await refusal_of(session, set_asset_own_development(session, seed.company_id, asset_id, True, seed.user_id))
    assert "OWN_DEVELOPMENT_NOT_CAPITALISED" in message
    assert await mark_audit(session, asset_id) == []

  async def test_records_a_mark_changed_by_a_plain_update_too_and_nothing_when_it_stands(self, session: AsyncSession) -> None:
    seed = await capitalising(session)
    asset_id = await insert_intangible(session, seed, "1010")
    await run(session, "UPDATE assets SET own_development = true WHERE id = :id", id=asset_id)
    await run(session, "UPDATE assets SET own_development = true, name = 'Plattformen' WHERE id = :id", id=asset_id)
    rows = await mark_audit(session, asset_id)
    # No signed-in user and no named one: the asset's creator, as write_audit_log records.
    assert len(rows) == 1
    assert rows[0]["user_id"] == seed.user_id


class TestTheFiscalYearsOwnFrameworks:
  @pytest.mark.needs_stub(SET_MODEL)
  async def test_lets_the_model_be_chosen_for_an_elected_k3_year_and_refuses_a_company_with_no_open_k3_year(self, session: AsyncSession) -> None:
    following, _ = await k3_next_year(session)
    assert await set_development_expenditure_model(session, following.company_id, "capitalise", following.user_id) == "capitalise"

    k2_only = await seed_company(session)
    await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=k2_only.company_id)
    code, message = await refusal_of(session, set_development_expenditure_model(session, k2_only.company_id, "capitalise", k2_only.user_id))
    assert code == "PT409"
    assert "DEVELOPMENT_MODEL_REFUSED" in message

  async def test_marks_own_development_acquired_in_the_k3_year_never_in_the_k2_year_before_it(self, session: AsyncSession) -> None:
    following, _ = await k3_next_year(session)
    await run(session, "UPDATE companies SET development_expenditure_model = 'capitalise' WHERE id = :c", c=following.company_id)
    in_k2_year = await insert_intangible(session, following, "1010", acquired=date(2026, 3, 1))
    _, message = await refusal_of(session, set_asset_own_development(session, following.company_id, in_k2_year, True, following.user_id))
    assert "OWN_DEVELOPMENT_NOT_CAPITALISED" in message
    in_k3_year = await insert_intangible(session, following, "1010", acquired=date(2027, 3, 1))
    await set_asset_own_development(session, following.company_id, in_k3_year, True, following.user_id)
    assert await own_development(session, in_k3_year) is True
