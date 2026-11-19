"""The transactions page's browser reads (api.transactions.page_reads), which replace the supabase-js queries of
BankSyncSinceLastVisit and BankSyncStatusChip (banking.web.02). Fortknox-only routes with no Accounted test: these
cases pin the PostgREST filters the components sent, against real rows, and the company scope RLS gave them."""

from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_transaction
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARK = "2026-05-01T12:00:00.000Z"


async def _created(session: AsyncSession, tx_id: UUID, at: datetime) -> None:
  await session.execute(text("UPDATE transactions SET created_at = :at WHERE id = :id"), {"at": at, "id": tx_id})


class TestBankSyncCount:
  async def test_counts_enable_banking_rows_created_after_the_marker_only(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    after = await insert_transaction(session, company, user.id, import_source="enable_banking")
    await _created(session, after, datetime(2026, 5, 2, tzinfo=UTC))
    before = await insert_transaction(session, company, user.id, import_source="enable_banking")
    await _created(session, before, datetime(2026, 4, 30, tzinfo=UTC))
    at_mark = await insert_transaction(session, company, user.id, import_source="enable_banking")
    await _created(session, at_mark, datetime(2026, 5, 1, 12, tzinfo=UTC))
    manual = await insert_transaction(session, company, user.id, import_source="manual")
    await _created(session, manual, datetime(2026, 5, 3, tzinfo=UTC))

    res = await client.get("/transactions/bank-sync-count", params={"since": MARK})

    assert res.status_code == 200
    assert res.json() == {"count": 1}

  async def test_does_not_count_another_companys_rows(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user.id, name="Annat AB", active=False)
    tx = await insert_transaction(session, other, user.id, import_source="enable_banking")
    await _created(session, tx, datetime(2026, 5, 2, tzinfo=UTC))

    res = await client.get("/transactions/bank-sync-count", params={"since": MARK})

    assert res.json() == {"count": 0}

  async def test_refuses_a_request_without_the_marker(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/transactions/bank-sync-count")).status_code == 400

  async def test_a_marker_the_database_cannot_read_is_an_error_not_a_zero(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/transactions/bank-sync-count", params={"since": "inte-ett-datum"})
    assert res.status_code == 500

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", f"/transactions/bank-sync-count?since={MARK}")).status_code == 401


class TestBankConnectionStatus:
  async def test_lists_the_companys_connections_with_the_chip_columns(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    conn = await insert_bank_connection(session, company, user.id, status="expired")
    other = await make_company(session, user.id, name="Annat AB", active=False)
    await insert_bank_connection(session, other, user.id)

    res = await client.get("/bank-connections/status")

    assert res.status_code == 200
    assert res.json() == {"data": [{"id": str(conn), "status": "expired", "last_synced_at": None, "consent_expires": None}]}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/bank-connections/status")).status_code == 401
