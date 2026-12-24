"""Port of src/lib/payments/orders/__tests__/apply-state.test.ts (4, 6 with the parametrized ones):
api.transactions.payments.order_apply_state against real orders and the lifecycle trigger."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payment_order_seed import insert_order
from api.transactions.payments.initiation_provider import ProviderPaymentState
from api.transactions.payments.order_apply_state import apply_provider_state
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RCVD: ProviderPaymentState = {"providerStatus": "RCVD", "status": "submitted", "messages": []}


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, account: UUID) -> None:
    self.session, self.company, self.user, self.account = session, company, user, account

  async def order(self, status: str, day: int = 20) -> dict[str, Any]:
    order_id = await insert_order(self.session, self.company, self.user.id, self.account, day=day, status=status)
    return {"id": UUID(order_id), "company_id": self.company, "status": status}

  async def apply(self, order: dict[str, Any], state: ProviderPaymentState, actor: UUID | None = None) -> str:
    return await apply_provider_state(self.session, order, state, actor, None)

  async def row(self, order: dict[str, Any]) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM payment_orders WHERE id = :id"), {"id": order["id"]})).mappings().one())

  async def events(self, order: dict[str, Any]) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT from_status, to_status, provider_status, actor_user_id, detail FROM payment_order_events
        WHERE payment_order_id = :id AND event_type = 'status_changed'
      """),
      {"id": order["id"]},
    )
    return [dict(row) for row in rows.mappings()]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user, await insert_cash_account(session, company))


class TestApplyProviderState:
  @pytest.mark.parametrize("status", ["awaiting_signature", "awaiting_second_signer", "accepted"])
  async def test_never_moves_an_order_backwards_on_rcvd_only_the_provider_status_is_written(self, world: World, status: str) -> None:
    order = await world.order(status)
    before = await world.row(order)
    assert await world.apply(order, RCVD) == status
    after = await world.row(order)
    assert (after["status"], after["provider_status"], after["signed_at"]) == (status, "RCVD", before["signed_at"])
    assert after["provider_status_at"] is not None
    assert await world.events(order) == []

  async def test_moves_a_signed_order_forward_when_the_bank_accepts_it_on_the_status_it_read(self, world: World) -> None:
    acsp: ProviderPaymentState = {"providerStatus": "ACSP", "status": "accepted", "messages": []}
    order = await world.order("awaiting_signature")
    assert await world.apply(order, acsp, world.user.id) == "accepted"
    row = await world.row(order)
    assert (row["status"], row["provider_status"], row["executed_at"]) == ("accepted", "ACSP", None)
    assert row["signed_at"] is not None
    assert await world.events(order) == [
      {"from_status": "awaiting_signature", "to_status": "accepted", "provider_status": "ACSP", "actor_user_id": world.user.id, "detail": {}}
    ]
    # Another run moved the order since it was read: nothing is written, and nothing is logged.
    executed: ProviderPaymentState = {"providerStatus": "ACSC", "status": "executed", "messages": []}
    assert await world.apply(order, executed) == "awaiting_signature"
    assert (await world.row(order))["provider_status"] == "ACSP"
    assert await world.apply({**order, "company_id": uuid4(), "status": "accepted"}, executed) == "accepted"
    assert len(await world.events(order)) == 1
    # Read again, it executes.
    assert await world.apply({**order, "status": "accepted"}, executed) == "executed"
    assert (await world.row(order))["executed_at"] is not None

  async def test_keeps_the_bank_reason_on_an_order_it_rejects_where_betalningar_att_gora_and_the_mail_read_it(self, world: World) -> None:
    order = await world.order("awaiting_second_signer")
    rjct: ProviderPaymentState = {
      "providerStatus": "RJCT",
      "status": "rejected",
      "messages": ["PSU_RIGHTS_MISSING"],
      "refusalCode": "PSU_RIGHTS_MISSING",
    }
    assert await world.apply(order, rjct) == "rejected"
    row = await world.row(order)
    assert (row["status"], row["provider_error_code"]) == ("rejected", "PSU_RIGHTS_MISSING")
    assert [event["detail"] for event in await world.events(order)] == [{"messages": ["PSU_RIGHTS_MISSING"]}]

  async def test_writes_no_reason_when_the_bank_gave_none_or_when_the_order_does_not_end(self, world: World) -> None:
    rejected = await world.order("accepted")
    await world.apply(rejected, {"providerStatus": "RJCT", "status": "rejected", "messages": []})
    waiting = await world.order("awaiting_signature", day=21)
    patc: ProviderPaymentState = {
      "providerStatus": "PATC",
      "status": "awaiting_second_signer",
      "messages": ["AUTHORISATION_PENDING_API"],
      "secondSignatureViaApi": True,
    }
    assert await world.apply(waiting, patc) == "awaiting_second_signer"
    assert (await world.row(rejected))["provider_error_code"] is None
    row = await world.row(waiting)
    assert row["provider_error_code"] is None
    assert row["signed_at"] is not None
    # Where the bank takes the second signature rides on the move that asks for one, and only there.
    detail = {"messages": ["AUTHORISATION_PENDING_API"], "second_signature_via_api": True}
    assert [event["detail"] for event in await world.events(waiting)] == [detail]
    await world.apply({**waiting, "status": "awaiting_second_signer"}, patc)
    assert len(await world.events(waiting)) == 1
