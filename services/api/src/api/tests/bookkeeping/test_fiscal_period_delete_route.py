"""Port of src/app/api/bookkeeping/fiscal-periods/[id]/__tests__/delete-route.test.ts (4): DELETE
/bookkeeping/fiscal-periods/{id} removes only an empty first räkenskapsår (crm#1450).

The TS mocked the delete_empty_fiscal_period RPC's answers; here the RPC is its Python port
(fiscal_year_service.delete_empty_fiscal_period_rpc, python_service) against real rows, so each case builds the
state that produces the answer the TS queued. The last class adds the RPC's other rules the TS left to its pg test.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def two_years(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  first = await insert_period(session, company, user.id, "2025-03-01", "2026-02-28", name="Räkenskapsår 2025/2026")
  second = await insert_period(session, company, user.id, "2026-03-01", "2027-02-28", previous_period_id=first)
  return first, second


async def exists(session: AsyncSession, period_id: UUID) -> bool:
  return (await session.execute(text("SELECT EXISTS (SELECT 1 FROM fiscal_periods WHERE id = :id)"), {"id": period_id})).scalar_one()


class TestDeleteFiscalPeriodRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    first, _ = await two_years(session, company, user)
    assert (await anonymous(app, "DELETE", f"/bookkeeping/fiscal-periods/{first}")).status_code == 401
    assert await exists(session, first)

  async def test_returns_404_when_the_year_is_not_the_company_s(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.delete(f"/bookkeeping/fiscal-periods/{uuid4()}")).status_code == 404

  async def test_refuses_a_year_that_holds_verifikat_with_409_and_names_every_blocker(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    _, second = await two_years(session, company, user)
    seeded = Seeded(user.id, company, second)
    for _ in range(3):
      await insert_draft_journal_entry(session, seeded, entry_date=date(2026, 6, 1))
    res = await client.delete(f"/bookkeeping/fiscal-periods/{second}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "FISCAL_PERIOD_DELETE_BLOCKED"
    assert "Bara företagets första räkenskapsår kan tas bort." in error["message"]
    assert "3 verifikationer" in error["message"]
    assert [b["code"] for b in error["details"]["blockers"]] == ["not_first_year", "has_entries"]
    assert await exists(session, second)

  async def test_removes_an_empty_first_year_with_the_acting_user(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    first, second = await two_years(session, company, user)
    res = await client.delete(f"/bookkeeping/fiscal-periods/{first}")
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(first)
    assert not await exists(session, first)
    # The next year becomes the first: its chain link is cleared.
    assert (await session.execute(text("SELECT previous_period_id FROM fiscal_periods WHERE id = :id"), {"id": second})).scalar_one() is None
    audit = (
      await session.execute(
        text("SELECT user_id, actor_id, description FROM audit_log WHERE table_name = 'fiscal_periods' AND record_id = :id AND description LIKE 'Removed%'"),
        {"id": first},
      )
    ).one()
    assert (audit.user_id, audit.actor_id) == (user.id, user.id)
    assert audit.description == 'Removed empty first fiscal period "Räkenskapsår 2025/2026" (2025-03-01 to 2026-02-28)'


class TestDeleteEmptyFiscalPeriodRules:
  async def blockers(self, client: httpx.AsyncClient, period_id: UUID) -> list[Any]:
    res = await client.delete(f"/bookkeeping/fiscal-periods/{period_id}")
    assert res.status_code == 409
    return [b["code"] for b in res.json()["error"]["details"]["blockers"]]

  async def test_the_only_year_stays(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    only = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    assert await self.blockers(client, only) == ["only_year"]

  async def test_a_locked_year_and_a_company_lock_date_over_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    first, _ = await two_years(session, company, user)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": first})
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, DATE '2025-06-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"u": user.id, "c": company},
    )
    assert await self.blockers(client, first) == ["period_locked", "company_lock_date"]

  async def test_issued_voucher_numbers(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    first, _ = await two_years(session, company, user)
    await session.execute(
      text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 4)"),
      {"u": user.id, "c": company, "p": first},
    )
    assert await self.blockers(client, first) == ["voucher_numbers_issued"]
