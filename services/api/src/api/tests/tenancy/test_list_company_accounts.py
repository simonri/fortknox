"""Port of tests/pg/list-company-accounts.pg.test.ts: list_company_accounts (20260723170000, reordered in 20260911190000),
the one-round-trip chart-of-accounts read behind ledger's GET /bookkeeping/accounts. The route treats the result as
select('*') ordered by account_number: filter parity, account_number order (never sort_order), the exact column set
of chart_of_accounts.

- run (7 cases): filtering, ordering, select(*) parity and the member's read, against the Python port
  (api.companies.accounts.list_company_accounts, python_service, the RPC's json_agg kept).
- not ported (2 cases): "is SECURITY INVOKER: a non-member sees zero rows through RLS" held the RLS boundary under an
  invoker function. Fortknox has no RLS (PLAN 4.1 step 4); the function is raw SQL that the CompanyScoped hook does not
  rewrite, and its one caller passes the request's resolved ctx.company_id, so a non-member never names another
  company (tests/tenancy/test_cross_tenant.py). "re-executing the migration SQL succeeds" re-ran a migration that
  created the SQL function; there is no SQL function to re-create.
"""

from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.companies.accounts import list_company_accounts
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_chart(session: AsyncSession, company_id: UUID) -> None:
  await seed_chart_of_accounts(session, company_id, "aktiebolag")


async def insert_account(
  session: AsyncSession, user_id: UUID, company_id: UUID, account_number: str, account_class: int, *, is_active: bool = True, sort_order: int = 0
) -> UUID:
  account_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (id, user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, is_active, sort_order)
      VALUES (:id, :u, :c, :n, :name, :cls, :grp, 'expense', 'debit', :active, :sort)
    """),
    {
      "id": account_id,
      "u": user_id,
      "c": company_id,
      "n": account_number,
      "name": f"Testkonto {account_number}",
      "cls": account_class,
      "grp": account_number[:2],
      "active": is_active,
      "sort": sort_order,
    },
  )
  return account_id


class TestFiltering:
  async def test_returns_only_active_rows_by_default_and_includes_inactive_with_active_only_false(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id)
    inactive_id = str(await insert_account(session, s.user_id, s.company_id, "9998", 8, is_active=False))

    active_rows = await list_company_accounts(session, s.company_id)
    assert len(active_rows) > 0
    assert all(r["is_active"] for r in active_rows)
    assert not any(r["id"] == inactive_id for r in active_rows)

    all_rows = await list_company_accounts(session, s.company_id, False)
    assert any(r["id"] == inactive_id for r in all_rows)
    assert len(all_rows) == len(active_rows) + 1

  async def test_filters_by_account_class(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id)

    class3 = await list_company_accounts(session, s.company_id, True, 3)
    assert len(class3) > 0
    assert all(r["account_class"] == 3 for r in class3)
    expected = (
      await session.execute(text("SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND is_active AND account_class = 3"), {"c": s.company_id})
    ).scalar_one()
    assert len(class3) == expected

  async def test_returns_an_empty_list_not_null_for_an_unknown_company_id(self, session: AsyncSession) -> None:
    assert await list_company_accounts(session, uuid4()) == []


class TestOrdering:
  async def test_orders_by_account_number_ignoring_sort_order(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # The seed leaves sort_order at 0 on every system account, the prod shape that made the old (sort_order, id) order
    # put the seeded block first.
    await seed_chart(session, s.company_id)
    seeded_sort_orders = (
      await session.execute(text("SELECT DISTINCT sort_order FROM chart_of_accounts WHERE company_id = :c AND is_system_account"), {"c": s.company_id})
    ).scalars()
    assert list(seeded_sort_orders) == [0]

    # User-added accounts carry sort_order = number, as the create routes write it, plus one with a sort_order far out
    # of sequence and an imported five-digit sub-account that must land directly after its parent 1930.
    await insert_account(session, s.user_id, s.company_id, "1110", 1, sort_order=1110)
    await insert_account(session, s.user_id, s.company_id, "6540", 6, sort_order=6540)
    await insert_account(session, s.user_id, s.company_id, "1220", 1, sort_order=99999)
    await insert_account(session, s.user_id, s.company_id, "19301", 1, sort_order=19301)

    numbers = [r["account_number"] for r in await list_company_accounts(session, s.company_id)]
    assert numbers[:3] == ["1110", "1220", "1510"]
    assert numbers.index("19301") == numbers.index("1930") + 1
    assert numbers.index("6540") == numbers.index("6530") + 1

    expected = (
      await session.execute(
        text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active ORDER BY account_number"), {"c": s.company_id}
      )
    ).scalars()
    assert numbers == list(expected)

  async def test_keeps_account_number_order_inside_a_class_filter(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id)
    await insert_account(session, s.user_id, s.company_id, "5000", 5, sort_order=5000)

    numbers = [r["account_number"] for r in await list_company_accounts(session, s.company_id, True, 5)]
    assert numbers[0] == "5000"
    assert numbers == sorted(numbers)


class TestSelectStarParity:
  async def test_each_element_carries_the_exact_column_set_of_chart_of_accounts(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id)

    rows = await list_company_accounts(session, s.company_id)
    assert len(rows) > 0
    columns = (
      await session.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'chart_of_accounts'"))
    ).scalars()
    expected_keys = sorted(columns)
    for row in rows:
      assert sorted(row.keys()) == expected_keys


class TestSecurity:
  async def test_a_member_sees_the_company_chart(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id)
    async with company_scope(session, s.user_id, s.company_id):
      rows = await list_company_accounts(session, s.company_id)
    assert len(rows) > 0
