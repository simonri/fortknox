"""Port of tests/pg/fiscal-period-tax-adjustments.pg.test.ts: fiscal_period_tax_adjustments' id default, the
guard_fiscal_period_tax_adjustment trigger (company must own the period; nothing changes once the period is locked),
the adjustment_type CHECK, and tenancy.

Tenancy without RLS (PLAN 4.1 step 4, 4.2):
- the read isolation runs inside api.companies.scoping.company_scope, the CompanyScoped hook;
- the owner's insert for the active company runs as the signed-in owner, as the TS did;
- the INSERT policy's two refusals (`company_id = current_active_company_id() AND current_user_can_write()`) have no
  database counterpart: the table has no writer-role trigger. The route that writes the table replaces them:
  PUT /bookkeeping/fiscal-periods/{id}/bokslutsdispositioner (api.bookkeeping.year_end_endpoints
  .dispositioner_adjustments) has `require_write=True`, which refuses a viewer with 403, and looks the period up in
  the request's active company, so another membership's period is PERIOD_NOT_FOUND. The two cases go through that
  route, with closing.save_tax_adjustments (closing's, still a PortStub) replaced by a recorder that must not be
  reached.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth.service import require_write_permission
from api.closing import service as closing
from api.companies.scoping import company_scope
from api.models.bookkeeping import FiscalPeriodTaxAdjustment
from api.models.user import User
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_fiscal_period, insert_user, refused, seed_company, set_active_company
from api.tests.tenancy.conftest import make_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_PUT = {
  "manualAdjustments": {"nonDeductibleExpenses": 0, "nonTaxableIncome": 0, "deficitCarryforward": 0},
  "detectedAccounts": {"6992": True, "8423": True},
}


def adjustments_url(period_id: UUID) -> str:
  return f"/bookkeeping/fiscal-periods/{period_id}/bokslutsdispositioner"


async def adjustment_count(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM fiscal_period_tax_adjustments WHERE company_id = :c"), {"c": company_id})).scalar_one()


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  """The calls the route makes to closing.save_tax_adjustments; the proposal it returns after is a fixed dict."""
  calls: list[tuple[Any, ...]] = []

  async def save_tax_adjustments(*args: Any) -> None:
    calls.append(args)

  async def build_dispositions_proposal(*_args: Any) -> dict[str, Any]:
    return {"entityType": "aktiebolag"}

  monkeypatch.setattr(closing, "save_tax_adjustments", save_tax_adjustments)
  monkeypatch.setattr(closing, "build_dispositions_proposal", build_dispositions_proposal)
  return calls


INSERT = """
  INSERT INTO fiscal_period_tax_adjustments
    (id, company_id, user_id, fiscal_period_id, adjustment_type, source, source_key, description, account_number, amount, included)
  VALUES (COALESCE(CAST(:id AS uuid), uuid_generate_v4()), :c, :u, :fp, 'non_deductible_expense', 'detected',
          'account:6992', 'Ej avdragsgill kostnad', '6992', 2994, true)
  RETURNING id
"""


async def insert_adjustment(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID) -> UUID:
  return (await session.execute(text(INSERT), {"id": uuid4(), "c": company_id, "u": user_id, "fp": fiscal_period_id})).scalar_one()


async def seeded_adjustment(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_adjustment(session, s.company_id, s.user_id, s.fiscal_period_id)


class TestFiscalPeriodTaxAdjustmentsConstraintsAndTenancy:
  async def test_uses_the_standard_uuid_default_and_locks_the_fiscal_period_in_the_guard(self, session: AsyncSession) -> None:
    row = (
      await session.execute(
        text("""
          SELECT pg_get_expr(d.adbin, d.adrelid) AS default_expression,
                 pg_get_functiondef('public.guard_fiscal_period_tax_adjustment()'::regprocedure) AS function_definition
            FROM pg_attrdef d
            JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
           WHERE d.adrelid = 'public.fiscal_period_tax_adjustments'::regclass AND a.attname = 'id'
        """)
      )
    ).one()
    assert "uuid_generate_v4" in row.default_expression
    assert "FOR UPDATE" in row.function_definition.upper()

  async def test_isolates_adjustments_by_company_membership(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    adjustment_id = await seeded_adjustment(session, owner)
    stranger = await insert_user(session)

    query = select(FiscalPeriodTaxAdjustment.id).where(FiscalPeriodTaxAdjustment.id == adjustment_id)
    async with company_scope(session, owner.user_id, owner.company_id):
      assert len((await session.execute(query)).all()) == 1
    async with company_scope(session, stranger, owner.company_id):
      assert (await session.execute(query)).all() == []

  async def test_rejects_a_company_that_does_not_own_the_fiscal_period(self, session: AsyncSession) -> None:
    first = await seed_company(session)
    second = await seed_company(session)
    async with refused(session, "(?i)does not match fiscal period company"):
      await insert_adjustment(session, first.company_id, first.user_id, second.fiscal_period_id)

  async def test_allows_an_owner_to_insert_an_adjustment_for_the_active_company(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    await set_active_company(session, owner.user_id, owner.company_id)
    async with as_user(session, owner.user_id, owner.company_id):
      assert (await require_write_permission(session, owner.user_id)).ok is True
      rows = (await session.execute(text(INSERT), {"id": None, "c": owner.company_id, "u": owner.user_id, "fp": owner.fiscal_period_id})).all()
    assert len(rows) == 1

  async def test_blocks_a_viewer_from_inserting_an_adjustment(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, saved: list[tuple[Any, ...]]
  ) -> None:
    owner = await seed_company(session)
    await insert_company_member(session, owner.company_id, user.id, "viewer")
    await set_active_company(session, user.id, owner.company_id)

    response = await client.put(adjustments_url(owner.fiscal_period_id), json=VALID_PUT)
    assert response.status_code == 403
    assert saved == []
    assert await adjustment_count(session, owner.company_id) == 0

  async def test_blocks_writes_to_a_member_company_that_is_not_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, saved: list[tuple[Any, ...]]
  ) -> None:
    # Owner of both, acting in `company`: the period of the other membership is not found in the active company.
    other_company_id = await make_company(session, user, name="Annat AB", active=False)
    other_period_id = await insert_fiscal_period(session, user.id, other_company_id)

    response = await client.put(adjustments_url(other_period_id), json=VALID_PUT)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PERIOD_NOT_FOUND"
    assert saved == []
    assert await adjustment_count(session, other_company_id) == 0

    # The same request for the active company's own period reaches the save, for the active company.
    own_period_id = await insert_fiscal_period(session, user.id, company)
    assert (await client.put(adjustments_url(own_period_id), json=VALID_PUT)).status_code == 200
    assert [(company_id, period_id) for _, company_id, period_id, *_ in saved] == [(company, str(own_period_id))]

  async def test_accepts_the_deficit_carryforward_adjustment_type_and_still_rejects_unknown_types(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    params = {"c": owner.company_id, "u": owner.user_id, "fp": owner.fiscal_period_id}
    inserted = (
      await session.execute(
        text("""
          INSERT INTO fiscal_period_tax_adjustments
            (company_id, user_id, fiscal_period_id, adjustment_type, source, source_key, description, account_number, amount, included)
          VALUES (:c, :u, :fp, 'deficit_carryforward', 'manual', 'manual:deficit_carryforward',
                  'Outnyttjat underskott från föregående beskattningsår', NULL, 250000, true)
          RETURNING id
        """),
        params,
      )
    ).all()
    assert len(inserted) == 1

    async with refused(session, "(?i)adjustment_type_check"):
      await session.execute(
        text("""
          INSERT INTO fiscal_period_tax_adjustments
            (company_id, user_id, fiscal_period_id, adjustment_type, source, source_key, description, account_number, amount, included)
          VALUES (:c, :u, :fp, 'some_other_type', 'manual', 'manual:other', 'Okänd justering', NULL, 1, true)
        """),
        params,
      )

  async def test_blocks_adjustment_changes_after_the_fiscal_period_is_locked(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    adjustment_id = await seeded_adjustment(session, owner)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": owner.fiscal_period_id})

    async with refused(session, "(?i)locked for tax adjustments"):
      await session.execute(text("UPDATE fiscal_period_tax_adjustments SET amount = 3000 WHERE id = :id"), {"id": adjustment_id})
    async with refused(session, "(?i)locked for tax adjustments"):
      await session.execute(text("DELETE FROM fiscal_period_tax_adjustments WHERE id = :id"), {"id": adjustment_id})
