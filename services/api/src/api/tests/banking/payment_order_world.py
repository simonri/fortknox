"""A company with real payment orders and a fake bank, for the suites of the order lifecycle and of who pays and signs
(cancel-answer, psu-continuity and prepare-lifecycle's approval cases)."""

import json
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import IngestLog, failing_statement
from api.tests.banking.payment_order_seed import insert_order, insert_signing
from api.tests.banking.payment_provider_fake import Provider
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider
from api.transactions.payments.order_lifecycle import cancel_payment_order
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DAY = 20
PAYMENT_ID = f"pay-{DAY}"
PRODUCT = "swedish-giro"


def minutes_ago(minutes: float) -> datetime:
  return datetime.now(UTC) - timedelta(minutes=minutes)


class PaymentOrderWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User, account: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self.account, self.monkeypatch = session, company, user.id, account, monkeypatch
    self.log = IngestLog([])
    self.ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=self.log)  # type: ignore[arg-type]

  def bank(self, **answers: Any) -> Provider:
    provider = Provider(**answers)

    async def registered(_company_id: Any) -> Provider:
      return provider

    self.monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", registered)
    return provider

  async def change(self, table: str, id_: Any, columns: Mapping[str, Any]) -> None:
    if columns:
      async with replica(self.session):
        moved = ", ".join(f"{c} = :{c}" for c in columns)
        await self.session.execute(text(f"UPDATE {table} SET {moved} WHERE id = :row_id"), {**columns, "row_id": id_})

  async def waiting(self, status: str = "submitted", *, signing: Mapping[str, Any] | None = None, in_signing: bool = True, **columns: Any) -> UUID:
    """waitingOrder: an order whose payment the bank holds, claimed long ago in a signing whose columns are `signing`."""
    batch = await insert_signing(self.session, self.company, self.user, "created") if in_signing else None
    if batch and signing:
      await self.change("payment_order_batches", batch, signing)
    order = UUID(await insert_order(self.session, self.company, self.user, self.account, day=DAY, status=status, signing=batch))
    await self.change("payment_orders", order, {"provider_payment_product": PRODUCT, "submitted_at": minutes_ago(60 * 24 * 60), **columns})
    return order

  async def cancel(self, order: UUID, *, signing_readable: bool = True, **input_: Any) -> OperationOutcome:
    async with nullcontext() if signing_readable else failing_statement(self.session, "FROM payment_order_batches"):
      return await cancel_payment_order(self.ctx, {"orderId": str(order), **input_})

  async def row(self, order: UUID) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM payment_orders WHERE id = :id"), {"id": order})).mappings().one())

  async def events(self, order: UUID) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT event_type, from_status, to_status, provider_status, actor_user_id, detail::text AS detail FROM payment_order_events
         WHERE payment_order_id = :id ORDER BY ctid
      """),
      {"id": order},
    )
    return [{**row, "detail": json.loads(row["detail"])} for row in rows.mappings()]
