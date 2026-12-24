"""Port of src/app/api/transactions/[id]/ignore/__tests__/route.test.ts (13): POST and DELETE
/transactions/{id}/ignore.

The fetched row and its anchors (transaction_voucher_links, invoice_payments, supplier_invoice_payments) are inserted
rows; "no update call" is the row unchanged; a failed update is a trigger refusing it.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica, set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, **columns)


async def ignored(session: AsyncSession, tx_id: UUID) -> Any:
  return (await fetch_row(session, "transactions", tx_id))["is_ignored"]


class TestIgnore:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", f"/transactions/{uuid4()}/ignore")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    await set_role(session, company, user.id, "viewer")
    res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 403
    assert await ignored(session, t) is False

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(f"/transactions/{uuid4()}/ignore")
    assert res.status_code == 404
    assert res.json() == {"error": "Transaction not found"}

  async def test_returns_409_when_the_transaction_is_already_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, journal_entry_id=await posted_entry(session, company, user))
    res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 409
    assert "redan bokförd" in res.json()["error"]
    assert await ignored(session, t) is False

  async def test_returns_409_for_a_bulk_booked_row_whose_verifikat_lives_in_transaction_voucher_links(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text("INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, 100)"),
        {"u": user.id, "c": company, "t": t, "je": await posted_entry(session, company, user)},
      )
    res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 409
    assert "redan bokförd" in res.json()["error"]
    assert await ignored(session, t) is False

  async def test_is_idempotent_when_the_transaction_is_already_ignored(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    before = await fetch_row(session, "transactions", t)
    res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 200
    assert res.json() == {"success": True, "already_ignored": True}
    assert await fetch_row(session, "transactions", t) == before

  async def test_marks_the_transaction_ignored(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await ignored(session, t) is True

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    async with refuse(session, "transactions", "UPDATE", message="db down", errcode="XX000"):
      res = await client.post(f"/transactions/{t}/ignore")
    assert res.status_code == 500
    assert res.json() == {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."}


class TestMalformedId:
  """uuidParams: a path id that is not a uuid names no row, so the route answers its 404 before it reads."""

  @pytest.mark.parametrize("method", ["POST", "DELETE"])
  async def test_answers_the_routes_404_to_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID, method: str) -> None:
    res = await client.request(method, "/transactions/tx-1/ignore")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"


class TestUnignore:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "DELETE", f"/transactions/{uuid4()}/ignore")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, is_ignored=True)
    await set_role(session, company, user.id, "viewer")
    assert (await client.delete(f"/transactions/{t}/ignore")).status_code == 403
    assert await ignored(session, t) is True

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/transactions/{uuid4()}/ignore")
    assert res.status_code == 404
    assert res.json() == {"error": "Transaction not found"}

  async def test_clears_the_ignore_flag(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, is_ignored=True)
    res = await client.delete(f"/transactions/{t}/ignore")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert await ignored(session, t) is False

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, is_ignored=True)
    async with refuse(session, "transactions", "UPDATE", message="db down", errcode="XX000"):
      res = await client.delete(f"/transactions/{t}/ignore")
    assert res.status_code == 500
    assert res.json() == {"error": "Något gick fel. Försök igen, och kontakta support om det fortsätter."}
