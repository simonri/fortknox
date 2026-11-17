"""Port of src/app/api/transactions/[id]/uncategorize/__tests__/route.test.ts (7): POST /transactions/{id}/uncategorize.

The fetched transaction and verifikat are inserted rows. The TS mocked reverseEntry; here the success case runs the
real engine storno, and the failure case replaces it with one that rejects as the mock did.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_transaction, replica, set_role
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def booked_tx(session: AsyncSession, company: UUID, user: User, *, status: str = "posted") -> tuple[UUID, UUID]:
  for number in ("1930", "5410"):
    await insert_account(session, company, user.id, number)
  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 100), ("5410", 100, 0)], status=status, voucher_number=1)
  await session.execute(
    text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 1)"),
    {"u": user.id, "c": company, "p": period},
  )
  async with replica(session):
    t = await insert_transaction(session, company, user.id, journal_entry_id=entry, is_business=True, category="expense_other")
  return t, entry


class TestUncategorize:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/tx-1/uncategorize")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t, entry = await booked_tx(session, company, user)
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"/transactions/{t}/uncategorize")).status_code == 403
    assert (await fetch_row(session, "journal_entries", entry))["status"] == "posted"

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(f"/transactions/{uuid4()}/uncategorize")
    assert res.status_code == 404
    assert res.json() == {"error": "Transaction not found"}

  async def test_returns_400_when_transaction_has_no_journal_entry(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await insert_transaction(session, company, user.id)
    res = await client.post(f"/transactions/{t}/uncategorize")
    assert res.status_code == 400
    assert res.json() == {"error": "Transaction has no journal entry"}

  async def test_returns_400_when_journal_entry_is_not_posted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t, _ = await booked_tx(session, company, user, status="draft")
    res = await client.post(f"/transactions/{t}/uncategorize")
    assert res.status_code == 400
    assert res.json() == {"error": "Journal entry is not posted"}

  async def test_returns_500_when_reversal_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, _ = await booked_tx(session, company, user)

    async def rejecting(*_args: Any, **_kwargs: Any) -> Any:
      raise Exception("Period is locked")

    monkeypatch.setattr(engine, "reverse_entry", rejecting)
    res = await client.post(f"/transactions/{t}/uncategorize")
    assert res.status_code == 500
    assert res.json() == {"error": "Kunde inte hantera transaktionen. Försök igen."}

  async def test_returns_200_and_reverses_entry_on_success(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t, entry = await booked_tx(session, company, user)
    res = await client.post(f"/transactions/{t}/uncategorize")
    assert res.status_code == 200, res.text
    assert res.json() == {"success": True}, res.text
    assert (await fetch_row(session, "journal_entries", entry))["status"] == "reversed"
    storno = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE reverses_id = :id"), {"id": entry})).scalar_one()
    assert storno == 1
    row = await fetch_row(session, "transactions", t)
    assert (row["is_business"], row["category"], row["journal_entry_id"]) == (None, None, None)
