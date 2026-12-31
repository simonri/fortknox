"""A company signing real payment orders at a fake bank, for the suites of order_signing: the orders, signings and invoices of
src/lib/payments/orders/__tests__/fixtures.ts as rows, and its fakeProvider's answers as the bank's defaults."""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.resource_psu import remember_batch_psu, stored_batch_signer
from api.companies import capabilities
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import insert_cash_account, replica
from api.tests.banking.payment_order_world import PaymentOrderWorld
from api.tests.banking.payment_provider_fake import Provider
from api.tests.fixtures.payment_orders import InvoiceWorld, create_order
from api.transactions.payments import order_signing
from api.transactions.payments.initiation_provider import PaymentProviderError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORIGIN = "https://app.accounted.se"
SIGNER = {"personalNumber": "19900101-1239", "ipAddress": "203.0.113.10", "userAgent": "UA"}
SIGNER_NUMBER = "199001011239"
KEPT_PSU = "198001019879"
"""The PSU-ID a signing's payments were created with, as the earlier signing kept it."""
PRODUCT = "swedish-giro"
RCVD = {"providerStatus": "RCVD", "status": "submitted", "messages": []}
CANCELLED = {"outcome": "cancelled", "providerStatus": "CANC"}
CAPABLE = {"decoupled": True, "redirect": True, "basket": {"supported": True, "maxPayments": 100}}
SPARBANK = {"bic": "SWEDSESS", "bank_name": "Sparbanken Skåne", "affiliated_aspsp_id": "08999", "psu_type": "personal"}
"""A paying account at a sparbank, consented to in the owner's own agreement."""
TAX = {
  "purpose": "skattekonto",
  "supplier_invoice_id": None,
  "payee_name": "Skatteverket",
  "payee_source": "skatteverket",
  "amount": Decimal("11000"),
  "reference": "1655446688087",
}


def bank_error(code: str, status: int | None = None, *, message: str = "refused", retryable: bool = False, unknown: bool = False) -> PaymentProviderError:
  return PaymentProviderError(message, code, retryable, status, unknown)


def qr(data: str | None) -> dict[str, Any]:
  return {"approach": "decoupled", "autostartToken": None, "qrData": data, "qrImage": None, "redirectUrl": None}


def started(authorisation: str = "auth-1", data: str = "bankid.qr.1") -> dict[str, Any]:
  return {"providerAuthorisationId": authorisation, "method": "qr", "state": "pending", "challenge": qr(data), "failureCode": None, "step": None}


def progress(state: str, *, challenge: Mapping[str, Any] | None = None, failure: str | None = None) -> dict[str, Any]:
  return {"state": state, "challenge": challenge, "failureCode": failure, "step": None}


def created(payment_id: str) -> dict[str, Any]:
  return {"providerPaymentId": payment_id, "product": PRODUCT, **RCVD}


def code_of(outcome: OperationOutcome) -> tuple[bool, str | None]:
  return outcome.ok, outcome.code


def picked(actual: Mapping[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(actual[key] for key in keys)


class SigningWorld(PaymentOrderWorld):
  _orders = 0
  _ids = uuid4().int >> 32 << 32

  def signs(self, **answers: Any) -> Provider:
    """fakeProvider: a bank that takes everything, with `answers` in place of its own."""
    created_payments = iter(range(1, 100))

    async def create_payment(*_: Any) -> dict[str, Any]:
      return created(f"pay-{next(created_payments)}")

    defaults: dict[str, Any] = {
      "get_bank_capabilities": CAPABLE,
      "get_company_verification": {"status": "valid", "validUntil": "2027-03-29"},
      "create_payment": create_payment,
      "create_signing_basket": {"providerBasketId": "basket-at-bank"},
      "start_signing": started(),
      "get_payment_state": RCVD,
      "cancel_payment": CANCELLED,
    }
    return self.bank(**{**defaults, **answers})

  async def invoice(self) -> UUID:
    supplier, invoice = uuid4(), uuid4()
    ids = {"id": invoice, "u": self.user, "c": self.company, "s": supplier, "n": str(invoice)[:8]}
    await self.session.execute(text("INSERT INTO suppliers (id, user_id, company_id, name, bankgiro) VALUES (:s, :u, :c, 'Derome Bygg AB', '5050-1055')"), ids)
    await self.session.execute(
      text("""
        INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                       subtotal, vat_amount, total, remaining_amount, status)
        VALUES (:id, :u, :c, :s, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c), :n,
                '2026-09-20', '2026-10-20', 590, 147.5, 737.5, 737.5, 'approved')
      """),
      ids,
    )
    return invoice

  async def order(self, **columns: Any) -> UUID:
    """order(): an approved payment of 737.50 kr for its own open supplier invoice, on a banking day far ahead. The ids rise in the order
    the orders were made: the claim creates the payments by id."""
    self._orders += 1
    new = await create_order(self.session, InvoiceWorld(self.user, self.company, await self.invoice(), self.account), "737.5")
    at = datetime(2026, 9, 30, 8, tzinfo=UTC) + timedelta(seconds=self._orders)
    id_ = UUID(int=self._ids + self._orders)
    async with replica(self.session):
      await self.session.execute(text("UPDATE payment_order_events SET payment_order_id = :id WHERE payment_order_id = :old"), {"id": id_, "old": new.id})
    ready = {"id": id_, "status": "approved", "requested_execution_date": date(2031, 10, 21), "approved_by": self.user, "created_at": at}
    await self.change("payment_orders", new.id, {**ready, **columns})
    return id_

  async def pays_from(self, order: UUID, debtor: Mapping[str, Any]) -> None:
    """The order's paying account, where its snapshot differs."""
    async with replica(self.session):
      await self.session.execute(
        text("UPDATE payment_orders SET debtor_snapshot = debtor_snapshot || CAST(:debtor AS jsonb) WHERE id = :id"),
        {"id": order, "debtor": json.dumps(debtor)},
      )

  async def orders(self, count: int) -> list[UUID]:
    return [await self.order() for _ in range(count)]

  async def signing(self, *orders: Mapping[str, Any], **batch: Any) -> tuple[UUID, list[UUID]]:
    """batch() over waitingOrder()s: a signing whose payments pay-1, pay-2... wait unsigned at the bank, `orders` saying where each one
    differs."""
    several = len(orders) > 1
    batch_id = await self.session.scalar(
      text("""
        INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, status, order_count, total_amount, currency)
        VALUES (:c, :u, 'open_payments', :target, 'created', :n, 737.5 * CAST(:n AS int), 'SEK') RETURNING id
      """),
      {"c": self.company, "u": self.user, "target": "basket" if several else "payment", "n": len(orders)},
    )
    await self.change("payment_order_batches", batch_id, {"provider_batch_id": "basket-old" if several else None, **batch})
    ids = []
    for n, columns in enumerate(orders, 1):
      at_bank = {
        "status": "submitted",
        "provider": "open_payments",
        "batch_id": batch_id,
        "provider_payment_id": f"pay-{n}",
        "provider_payment_product": PRODUCT,
        "provider_status": "RCVD",
        "submitted_at": datetime.now(UTC),
      }
      ids.append(await self.order(**{**at_bank, **columns}))
    return batch_id, ids

  async def start(self, orders: Sequence[UUID], **input_: Any) -> OperationOutcome:
    return await order_signing.start_payment_signing(self.ctx, {"orderIds": [str(o) for o in orders], "method": "qr", "signer": SIGNER, **input_})

  async def restart(self, batch: UUID, **input_: Any) -> OperationOutcome:
    return await order_signing.restart_payment_signing(self.ctx, {"batchId": str(batch), "method": "qr", "signer": SIGNER, **input_})

  async def poll(self, batch: UUID, **input_: Any) -> OperationOutcome:
    return await order_signing.poll_payment_signing(self.ctx, {"batchId": str(batch), "signer": SIGNER, **input_})

  async def batch(self, batch_id: Any) -> dict[str, Any]:
    row = await self.session.execute(text("SELECT * FROM payment_order_batches WHERE id = CAST(CAST(:id AS text) AS uuid)"), {"id": str(batch_id)})
    return dict(row.mappings().one())

  async def signings(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM payment_order_batches WHERE company_id = :c"), {"c": self.company})
    return [dict(row) for row in rows.mappings()]

  async def statuses(self, orders: Sequence[UUID]) -> list[str]:
    return [(await self.row(o))["status"] for o in orders]

  async def named(self, order: UUID, event_type: str) -> list[dict[str, Any]]:
    return [e["detail"] for e in await self.events(order) if e["event_type"] == event_type]

  async def signing_events(self, batch_id: Any) -> list[tuple[str, dict[str, Any]]]:
    """The events of the signing itself, not of one of its orders."""
    rows = await self.session.execute(
      text("""
        SELECT event_type, detail FROM payment_order_events
         WHERE batch_id = CAST(CAST(:id AS text) AS uuid) AND payment_order_id IS NULL ORDER BY ctid
      """),
      {"id": str(batch_id)},
    )
    return [(row.event_type, row.detail) for row in rows]

  async def second_signer_recorded(self, order: UUID, batch: UUID, detail: Mapping[str, Any]) -> None:
    """The order's move to awaiting_second_signer, with what the bank said."""
    await self.session.execute(
      text("""
        INSERT INTO payment_order_events (company_id, payment_order_id, batch_id, event_type, from_status, to_status, detail)
        VALUES (:c, :o, :b, 'status_changed', 'awaiting_signature', 'awaiting_second_signer', CAST(:detail AS jsonb))
      """),
      {"c": self.company, "o": order, "b": batch, "detail": json.dumps(detail)},
    )

  async def close_invoice(self, order: UUID) -> None:
    invoice = (await self.row(order))["supplier_invoice_id"]
    await self.change("supplier_invoices", invoice, {"status": "paid", "remaining_amount": 0})

  async def keep(self, batch: UUID, ip: str | None = None) -> None:
    await remember_batch_psu(self.session, batch_id=batch, company_id=self.company, personal_number=KEPT_PSU, ip_address=ip)

  async def kept(self, batch: Any) -> tuple[str | None, str | None]:
    signer = await stored_batch_signer(self.session, batch)
    return signer.psu_id, signer.ip_address

  async def signers_remembered(self) -> int:
    return await self.session.scalar(text("SELECT count(*) FROM payment_signers WHERE user_id = :u"), {"u": self.user}) or 0

  def logged(self, message: str) -> list[dict[str, Any]]:
    return [line for line in self.log.lines if line["msg"] == message]

  def loses_the_payment_id(self, *, lands: bool) -> None:
    """The write of the bank's payment id answers with an error: it landed all the same, or never does."""
    real = order_signing.write_quietly

    async def write(session: Any, sql: str, params: Mapping[str, Any]) -> int:
      if "provider_payment_id = :payment" not in sql:
        return await real(session, sql, params)
      if lands:
        await real(session, sql, params)
      return 0

    self.monkeypatch.setattr(order_signing, "write_quietly", write)

  def cannot_read_signing(self, *, after: int) -> None:
    """The signing's reads that are handled answer an error once `after` of them were answered."""
    real, answered = order_signing._reload_batch, 0

    async def read(ctx: Any, batch_id: UUID) -> Any:
      nonlocal answered
      answered += 1
      if answered <= after:
        return await real(ctx, batch_id)
      async with ctx.session.begin_nested():
        await ctx.session.execute(text("SELECT 1 / 0"))

    self.monkeypatch.setattr(order_signing, "_reload_batch", read)

  @asynccontextmanager
  async def orders_cannot_enter_signing(self) -> AsyncIterator[None]:
    """The move of a signing's orders to awaiting_signature is refused by the database."""
    await self.session.execute(
      text("""
        CREATE FUNCTION refuse_signing_move() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN IF NEW.status = 'awaiting_signature' THEN RAISE EXCEPTION 'connection reset'; END IF; RETURN NEW; END $$
      """)
    )
    await self.session.execute(text("CREATE TRIGGER refuse_signing_move BEFORE UPDATE ON payment_orders FOR EACH ROW EXECUTE FUNCTION refuse_signing_move()"))
    try:
      yield
    finally:
      await self.session.execute(text("DROP TRIGGER refuse_signing_move ON payment_orders"))
      await self.session.execute(text("DROP FUNCTION refuse_signing_move()"))


async def signing_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
  """A paying company with an org number, whose app origin (https://app.accounted.se) is the canonical one."""

  async def has_capability(*_: Any, **__: Any) -> bool:
    return True

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", "")
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", ORIGIN)
  await session.execute(text("UPDATE companies SET org_number = '5566778899' WHERE id = :c"), {"c": company})
  return SigningWorld(session, company, user, await insert_cash_account(session, company), monkeypatch)
