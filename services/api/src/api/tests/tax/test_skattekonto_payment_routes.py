"""GET /skattekonto/payment-orders, the Skattekonto page's supabase-js read (Fortknox-only; Accounted had no test of it)."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.banking.payment_signing_world import TAX, signing_world
from api.tests.bookkeeping.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STARTED = datetime(2026, 11, 11, 8, tzinfo=UTC)
URL = "/skattekonto/payment-orders"


class TestSkattekontoPaymentOrders:
  async def test_lists_the_payments_the_saldo_may_not_show_each_with_its_signing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await signing_world(session, company, user, monkeypatch)
    await world.signing({**TAX, "status": "awaiting_signature", "amount": Decimal("5000.50")}, status="awaiting_signature", signing_started_at=STARTED)
    await world.order(**TAX, status="executed", provider="open_payments", executed_at=STARTED)
    # Not read: a draft, one the person cancelled and a supplier payment.
    await world.order(**TAX, status="draft", requested_execution_date=date(2031, 10, 22))
    await world.order(**TAX, status="cancelled")
    await world.order(status="approved")

    response = await client.get(URL)
    assert response.status_code == 200
    waiting, executed = sorted(response.json()["data"], key=lambda row: row["status"])
    assert (waiting["amount"], waiting["status"], waiting["executed_at"]) == (5000.5, "awaiting_signature", None)
    assert waiting["signing"]["status"] == "awaiting_signature"
    assert datetime.fromisoformat(waiting["signing"]["signing_started_at"]) == STARTED
    assert (executed["amount"], executed["status"], executed["signing"]) == (11000, "executed", None)
    assert datetime.fromisoformat(executed["executed_at"]) == STARTED

  async def test_never_another_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    await (await signing_world(session, other, user, monkeypatch)).order(**TAX, status="approved")
    assert (await client.get(URL)).json() == {"data": []}

  async def test_a_failed_read_is_a_500(self, client: httpx.AsyncClient, company: UUID, broken_statement: Callable[[str], None]) -> None:
    broken_statement("FROM payment_orders o")
    assert (await client.get(URL)).status_code == 500

  async def test_needs_a_sign_in(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401
