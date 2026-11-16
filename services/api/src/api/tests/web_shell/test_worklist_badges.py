"""GET /dashboard/worklist-badges: the counts of Accounted's src/lib/hooks/use-worklist-badges.ts (web_shell.web.03).

Accounted had no test for the hook. These pin its three predicates (unbooked bank transactions plus unbooked
skattekonto rows make `uncategorized`, pending agent operations make `pendingOperations`), the company filter, a
non-member company counting 0 (RLS answered it with no rows) and a failed count reading 0.
"""

from datetime import date
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from api.web_shell import worklist
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/dashboard/worklist-badges"


async def add_transaction(session: AsyncSession, user: User, company_id: UUID, *, is_business: bool | None = None, is_ignored: bool = False) -> None:
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, date, description, amount, is_business, is_ignored)
      VALUES (:id, :c, :u, :d, 'Kortköp', -100, :b, :i)
    """),
    {"id": uuid4(), "c": company_id, "u": user.id, "d": date(2026, 3, 1), "b": is_business, "i": is_ignored},
  )


async def add_skattekonto_row(
  session: AsyncSession, user: User, company_id: UUID, *, status: str = "booked", booked: bool = False, is_ignored: bool = False
) -> None:
  entry_id = None
  if booked:
    # Any journal entry will do for the link; the count only asks whether one is set.
    period = await insert_fiscal_period(session, user.id, company_id)
    entry_id = (
      await session.execute(
        text("""
          INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, entry_date, description, status, source_type)
          VALUES (:u, :c, :p, 0, '2026-03-12', 'Skattekonto', 'draft', 'manual') RETURNING id
        """),
        {"u": user.id, "c": company_id, "p": period},
      )
    ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions
        (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id, is_ignored)
      VALUES (:id, :c, :k, '2026-03-12', 'Debiterad preliminärskatt', -1000, :s, :je, :i)
    """),
    {"id": uuid4(), "c": company_id, "k": str(uuid4()), "s": status, "je": entry_id, "i": is_ignored},
  )


async def add_operation(session: AsyncSession, user: User, company_id: UUID, *, status: str = "pending") -> None:
  await session.execute(
    text("""
      INSERT INTO pending_operations (id, company_id, user_id, operation_type, title, status)
      VALUES (:id, :c, :u, 'create_customer', 'Skapa kund', :s)
    """),
    {"id": uuid4(), "c": company_id, "u": user.id, "s": status},
  )


@pytest.mark.asyncio
class TestWorklistBadges:
  async def test_requires_a_signed_in_user(self, app: FastAPI) -> None:
    app.dependency_overrides[request_user] = lambda: None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      res = await anonymous.get(URL, params={"company_id": str(uuid4())})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_empty_company_counts_zero(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    res = await client.get(URL, params={"company_id": str(company_id)})
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    assert res.json() == {"uncategorized": 0, "pendingOperations": 0}

  async def test_unbooked_transactions_count(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await add_transaction(session, user, company_id)
    await add_transaction(session, user, company_id)
    # Classified (business or private) and ignored rows are not waiting.
    await add_transaction(session, user, company_id, is_business=True)
    await add_transaction(session, user, company_id, is_business=False)
    await add_transaction(session, user, company_id, is_ignored=True)
    body = (await client.get(URL, params={"company_id": str(company_id)})).json()
    assert body == {"uncategorized": 2, "pendingOperations": 0}

  async def test_unbooked_skattekonto_rows_join_the_uncategorized_count(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await add_transaction(session, user, company_id)
    await add_skattekonto_row(session, user, company_id)
    # Upcoming rows, rows with a journal entry and ignored rows are not waiting.
    await add_skattekonto_row(session, user, company_id, status="upcoming")
    await add_skattekonto_row(session, user, company_id, booked=True)
    await add_skattekonto_row(session, user, company_id, is_ignored=True)
    body = (await client.get(URL, params={"company_id": str(company_id)})).json()
    assert body == {"uncategorized": 2, "pendingOperations": 0}

  async def test_pending_operations_count(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await add_operation(session, user, company_id)
    await add_operation(session, user, company_id, status="committed")
    await add_operation(session, user, company_id, status="rejected")
    body = (await client.get(URL, params={"company_id": str(company_id)})).json()
    assert body == {"uncategorized": 0, "pendingOperations": 1}

  async def test_counts_only_the_named_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    first = await make_company(session, user, name="Första AB")
    second = await make_company(session, user, name="Andra AB")
    await add_transaction(session, user, first)
    await add_operation(session, user, second)
    assert (await client.get(URL, params={"company_id": str(first)})).json() == {"uncategorized": 1, "pendingOperations": 0}
    assert (await client.get(URL, params={"company_id": str(second)})).json() == {"uncategorized": 0, "pendingOperations": 1}

  async def test_a_company_the_user_is_not_a_member_of_counts_zero(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    other = User(id=uuid4(), auth0_sub=f"auth0|{uuid4()}", email=f"{uuid4()}@example.com")
    session.add(other)
    await session.flush()
    foreign = await make_company(session, other)
    await add_transaction(session, other, foreign)
    await add_operation(session, other, foreign)
    body = (await client.get(URL, params={"company_id": str(foreign)})).json()
    assert body == {"uncategorized": 0, "pendingOperations": 0}

  async def test_a_failed_count_reads_zero(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await make_company(session, user)
    await add_transaction(session, user, company_id)
    await add_operation(session, user, company_id)
    monkeypatch.setattr(worklist, "UNBOOKED_SKATTEKONTO_SQL", "SELECT count(*) FROM no_such_table WHERE :c IS NOT NULL")
    body = (await client.get(URL, params={"company_id": str(company_id)})).json()
    # The other two counts still answer.
    assert body == {"uncategorized": 1, "pendingOperations": 1}

  async def test_rejects_a_malformed_company_id(self, client: httpx.AsyncClient) -> None:
    res = await client.get(URL, params={"company_id": "not-a-uuid"})
    assert res.status_code == 422
