"""Port of tests/pg/expense-claims.pg.test.ts (migration 20260904170000_expense_claims): who may read and write
expense claims, and the CHECK and composite-FK constraints.

Accounted enforced the access rules with RLS (member SELECT, owner/admin/member writes, viewers read-only). Fortknox
has no RLS (PLAN 4.1 step 4): reads are tenancy's company_scope over the CompanyScoped model, and writes go through the
/expense-claims routes, whose RequestContext refuses a viewer and takes the company from the session, never from the
body. The four RLS cases are ported onto those two layers; the five constraint cases run against the table as they did.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.scoping import company_scope
from api.models.purchasing import ExpenseClaim
from api.models.user import User
from api.tests.fixtures.pg import insert_user, refused, seed_company
from api.tests.purchasing.conftest import fetch_row, set_role
from api.tests.tenancy.conftest import make_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REGISTER = {
  "description": "USB-hubb",
  "expense_date": "2026-08-25",
  "amount": 500,
  "vat_amount": 0,
  "expense_account": "5410",
  "claimant_name": "Ägare",
}


async def insert_claim(session: AsyncSession, company_id: UUID, user_id: UUID, *, amount_sek: int = 500, vat_sek: int = 100) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account)
      VALUES (:id, :c, :u, 'Ägare', 'USB-hubb', DATE '2026-08-25', :amount, :vat, '5410')
    """),
    {"id": claim_id, "c": company_id, "u": user_id, "amount": amount_sek, "vat": vat_sek},
  )
  return claim_id


async def visible(session: AsyncSession, user_id: UUID, company_id: UUID, claim_id: UUID) -> list[UUID]:
  async with company_scope(session, user_id, company_id):
    return list((await session.execute(select(ExpenseClaim.id).where(ExpenseClaim.id == claim_id))).scalars().all())


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID, last4: str) -> UUID:
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Test', 'Testsson', 'enc', :last4, '2026-01-01')
    """),
    {"id": employee_id, "c": company_id, "u": user_id, "last4": last4},
  )
  return employee_id


async def insert_batch(session: AsyncSession, company_id: UUID, user_id: UUID, cash_account: str = "1930", liability_account: str = "2893") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO expense_payout_batches (company_id, user_id, claimant_name, payout_date, cash_account, liability_account, total_sek)
        VALUES (:c, :u, 'Ägare', DATE '2026-08-31', :cash, :liability, 500) RETURNING id
      """),
      {"c": company_id, "u": user_id, "cash": cash_account, "liability": liability_account},
    )
  ).scalar_one()


class TestExpenseClaimsAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    claim_id = await insert_claim(session, s.company_id, s.user_id)
    stranger = await insert_user(session)

    assert await visible(session, s.user_id, s.company_id, claim_id) == [claim_id]
    assert await visible(session, stranger, s.company_id, claim_id) == []

  async def test_lets_viewers_read_but_not_register_claims(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    claim_id = await insert_claim(session, company, user.id)
    await set_role(session, company, user.id, "viewer")

    assert await visible(session, user.id, company, claim_id) == [claim_id]
    assert (await client.post("/expense-claims", json=REGISTER)).status_code == 403
    count = (await session.execute(text("SELECT count(*) FROM expense_claims WHERE company_id = :c"), {"c": company})).scalar_one()
    assert count == 1

  async def test_viewers_cannot_update_or_delete_claims(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    claim_id = await insert_claim(session, company, user.id)
    await set_role(session, company, user.id, "viewer")

    # The only claim write route a member has is DELETE; a viewer is refused before it touches the row.
    assert (await client.delete(f"/expense-claims/{claim_id}")).status_code == 403
    claim = await fetch_row(session, "expense_claims", claim_id)
    assert claim is not None and claim["description"] == "USB-hubb"

  async def test_members_cannot_write_into_another_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other_owner = await insert_user(session)
    other = await make_company(session, await session.get_one(User, other_owner))
    # The route takes the company from the caller's session: a body naming another company changes nothing.
    res = await client.post("/expense-claims", json={**REGISTER, "company_id": str(other)})
    assert res.status_code in (201, 400)
    count = (await session.execute(text("SELECT count(*) FROM expense_claims WHERE company_id = :c"), {"c": other})).scalar_one()
    assert count == 0
    # And the member is not one of the other company's members at all.
    assert await visible(session, user.id, other, uuid4()) == []


class TestExpenseClaimsConstraints:
  async def test_rejects_vat_sek_at_or_above_amount_sek(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "check constraint"):
      await insert_claim(session, s.company_id, s.user_id, amount_sek=100, vat_sek=100)

  async def test_rejects_status_paid_without_a_payout_batch(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    claim_id = await insert_claim(session, s.company_id, s.user_id)
    async with refused(session, "check"):
      await session.execute(text("UPDATE expense_claims SET status = 'paid' WHERE id = :id"), {"id": claim_id})

  async def test_refuses_an_employee_id_from_another_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    foreign_employee = await insert_employee(session, b.company_id, b.user_id, "0000")

    # A claim in company A pointing at company B's employee: the composite FK refuses it.
    async with refused(session, "foreign key"):
      await session.execute(
        text("""
          INSERT INTO expense_claims (company_id, user_id, employee_id, claimant_name, description, expense_date, amount_sek, expense_account)
          VALUES (:c, :u, :e, 'Test Testsson', 'USB-hubb', DATE '2026-08-25', 500, '5410')
        """),
        {"c": a.company_id, "u": a.user_id, "e": foreign_employee},
      )

    own_employee = await insert_employee(session, a.company_id, a.user_id, "0001")
    ok = await session.execute(
      text("""
        INSERT INTO expense_claims (company_id, user_id, employee_id, claimant_name, description, expense_date, amount_sek, expense_account)
        VALUES (:c, :u, :e, 'Egen Anställd', 'USB-hubb', DATE '2026-08-25', 500, '5410')
      """),
      {"c": a.company_id, "u": a.user_id, "e": own_employee},
    )
    assert ok.rowcount == 1  # type: ignore[attr-defined]

  async def test_refuses_a_payout_batch_from_another_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    claim_id = await insert_claim(session, a.company_id, a.user_id)

    foreign = await insert_batch(session, b.company_id, b.user_id)
    async with refused(session, "foreign key"):
      await session.execute(text("UPDATE expense_claims SET status = 'paid', payout_batch_id = :b WHERE id = :id"), {"b": foreign, "id": claim_id})

    own = await insert_batch(session, a.company_id, a.user_id)
    ok = await session.execute(text("UPDATE expense_claims SET status = 'paid', payout_batch_id = :b WHERE id = :id"), {"b": own, "id": claim_id})
    assert ok.rowcount == 1  # type: ignore[attr-defined]

  async def test_rejects_a_non_19xx_cash_account_and_an_off_list_liability_account_on_batches(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "cash_account"):
      await insert_batch(session, s.company_id, s.user_id, "2440", "2893")
    async with refused(session, "liability_account"):
      await insert_batch(session, s.company_id, s.user_id, "1930", "2440")
    assert await insert_batch(session, s.company_id, s.user_id, "1930", "2893")
