"""Port of src/app/api/transactions/[id]/__tests__/route.test.ts (19): DELETE and PATCH /transactions/{id}.

The TS queued the fetched row and the write's answer. Here the fetched row is inserted (booked/matched references
written with FK enforcement off), a refused DELETE is a trigger raising the queued error, and the optimistic-lock
miss is a BEFORE UPDATE trigger that skips the row, the UPDATE that matched nothing.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica, set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, **columns)


async def exists(session: AsyncSession, tx_id: UUID) -> bool:
  return bool((await session.execute(text("SELECT count(*) FROM transactions WHERE id = :id"), {"id": tx_id})).scalar_one())


@asynccontextmanager
async def updates_match_nothing(session: AsyncSession) -> AsyncIterator[None]:
  """The row is booked between the route's read and its write: the UPDATE's re-asserted gate matches no row."""
  await session.execute(text("CREATE FUNCTION skip_tx_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text("CREATE TRIGGER skip_tx_update BEFORE UPDATE ON transactions FOR EACH ROW EXECUTE FUNCTION skip_tx_update()"))
  try:
    yield
  finally:
    await session.execute(text("DROP TRIGGER skip_tx_update ON transactions"))
    await session.execute(text("DROP FUNCTION skip_tx_update()"))


class TestDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "DELETE", "/transactions/tx-1")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_authenticates_through_the_wrapper_and_deletes(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # TS: requireAuth is called once and supabase.auth.getUser() never (the MFA gate lives in the wrapper). Here the
    # route has no session lookup of its own: the signed-in request goes through with_route_context and deletes.
    t = await tx(session, company, user)
    assert (await client.delete(f"/transactions/{t}")).status_code == 200
    assert not await exists(session, t)

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    await set_role(session, company, user.id, "viewer")
    assert (await client.delete(f"/transactions/{t}")).status_code == 403
    assert await exists(session, t)

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/transactions/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_returns_409_with_an_actionable_code_when_transaction_has_a_journal_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, journal_entry_id=uuid4())
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_BOOKED"
    assert any(word in res.json()["error"]["message"] for word in ("Bankavstämning", "storna"))

  async def test_blocks_deleting_an_unbooked_bank_synced_transaction(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, bank_connection_id=uuid4())
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_IMPORTED"
    message = res.json()["error"]["message"].lower()
    assert "banken" in message or "ignorera" in message
    assert await exists(session, t)

  async def test_blocks_deleting_an_unbooked_csv_imported_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, import_source="csv_nordea")
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_IMPORTED"

  async def test_blocks_deleting_an_unbooked_enable_banking_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, import_source="enable_banking")
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_IMPORTED"

  async def test_deletes_a_manually_added_unbooked_transaction(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert not await exists(session, t)

  @pytest.mark.parametrize("source", ["manual", "mcp"])
  async def test_deletes_an_unbooked_in_app_transaction_created_via(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, source: str
  ) -> None:
    t = await tx(session, company, user, import_source=source)
    res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 200
    assert res.json() == {"success": True}

  async def test_returns_500_with_a_structured_code_when_deletion_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    async with refuse(session, "transactions", "DELETE", message="DB error", errcode="XX000"):
      res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_FAILED"

  async def test_returns_409_with_an_audit_trail_code_when_the_immutability_trigger_blocks_the_delete(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, import_source="manual")
    async with refuse(session, "transactions", "DELETE", message="Audit log entries cannot be modified or deleted", errcode="P0001"):
      res = await client.delete(f"/transactions/{t}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_DELETE_HAS_AUDIT_TRAIL"
    message = res.json()["error"]["message"]
    assert "matchningshistorik" in message or "Bankavstämning" in message


def patch(client: httpx.AsyncClient, tx_id: Any, body: Any) -> Any:
  return client.patch(f"/transactions/{tx_id}", json=body)


class TestPatchTitle:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", "/transactions/tx-1", json={"description": "Ny titel"})).status_code == 401

  async def test_returns_400_when_the_title_is_empty_or_whitespace_only(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await patch(client, uuid4(), {"description": "   "})).status_code == 400

  async def test_returns_404_when_the_transaction_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await patch(client, uuid4(), {"description": "Ny titel"})).status_code == 404

  async def test_returns_409_when_the_transaction_is_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, description="X", original_description="X", journal_entry_id=uuid4())
    res = await patch(client, t, {"description": "Ny titel"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_TITLE_LOCKED"

  async def test_returns_409_when_matched_to_an_invoice_even_if_journal_entry_id_is_null(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, description="X", original_description="X", invoice_id=uuid4())
    assert (await patch(client, t, {"description": "Ny titel"})).status_code == 409

  async def test_updates_the_title_for_an_editable_transaction(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, description="ICA", original_description="ICA")
    res = await patch(client, t, {"description": "Lunch med kund"})
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Lunch med kund"
    assert (await fetch_row(session, "transactions", t))["description"] == "Lunch med kund"

  async def test_restores_the_original_title_when_the_new_title_equals_original_description(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, description="Lunch med kund", original_description="ICA MAXI")
    res = await patch(client, t, {"description": "ICA MAXI"})
    assert res.status_code == 200
    assert res.json()["data"]["title_edited_at"] is None

  async def test_returns_409_when_the_row_is_matched_or_booked_between_read_and_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user, description="ICA", original_description="ICA")
    async with updates_match_nothing(session):
      res = await patch(client, t, {"description": "Ny titel"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_TITLE_LOCKED"
