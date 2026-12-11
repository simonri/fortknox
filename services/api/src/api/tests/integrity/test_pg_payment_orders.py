"""Port of tests/pg/payment-orders.pg.test.ts: bank payment orders (20261010090000_payment_orders.sql and the
migrations after it).

What runs here pins the kept SQL: the lifecycle trigger enforce_payment_order_lifecycle (status moves, the instruction
frozen after draft, write-once provider ids, an unknown bank outcome resolved only by a debit or a person, back to
approved only when the bank holds nothing, a create in flight moving nothing), the settlement CHECK, the batch
lifecycle and its CHECKs, refuse_batch_item_for_invoice_in_payment, cancel_open_payment_orders_for_closed_invoice, the
composite cash account foreign key, the delete and truncate guards, the audit trigger ignoring polls, and the
members-read half of RLS under tenancy's company_scope (PLAN 4.2). Orders are written by
tests/fixtures/payment_orders.create_order, create_payment_orders' INSERT and 'created' event without its checks.

The RPCs are python_service functions banking ports with src/lib/payments/orders (banking.api.15-17):
create_payment_orders, claim_payment_orders_for_signing, rebatch_payment_orders_for_signing, release_payment_order,
sweep_stale_payment_order_claims and resolve_payment_order. A case that asserts what one of them answers or writes
(every refusal code, idempotency, the derived payee check, claims, rebatches, releases, the sweep, a person's
resolution) is a needs_stub test against its stub, with the scenario and the values of the TS. Their write-role
guard ('no write role') is needs_stub too.

Dropped under PLAN 4.1 step 4 (no client database roles, no RLS; DECISIONS platform.tests.01): the EXECUTE grants of
the RPCs (the second half of 'refuses a viewer, a non-member and any browser session' and of 'is for a member who may
write, through the server only') and 'refuses direct writes from a browser session, even for the owner'.
"""

import json
import re
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import PaymentOrder, PaymentOrderEvent
from api.tests.fixtures.payment_orders import DEBTOR_IBAN, InvoiceWorld, create_order, seed_supplier_invoice
from api.tests.fixtures.pg import insert_cash_account, insert_company_member, insert_user, refused, scalar, seed_company
from api.transactions.payments.create_orders import create_payment_orders
from api.transactions.payments.order_lifecycle import resolve_payment_order
from api.transactions.payments.order_release import release_payment_order
from api.transactions.payments.order_signing import claim_payment_orders_for_signing, rebatch_payment_orders_for_signing
from api.transactions.payments.order_sync import sweep_stale_payment_order_claims
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CREATE = "api.transactions.payments.create_orders.create_payment_orders"
CLAIM = "api.transactions.payments.order_signing.claim_payment_orders_for_signing"
REBATCH = "api.transactions.payments.order_signing.rebatch_payment_orders_for_signing"
RELEASE = "api.transactions.payments.order_release.release_payment_order"
SWEEP = "api.transactions.payments.order_sync.sweep_stale_payment_order_claims"
RESOLVE = "api.transactions.payments.order_lifecycle.resolve_payment_order"

DEBTOR = {"iban": DEBTOR_IBAN, "bic": "ESSESESS", "name": "Företagskonto", "currency": "SEK", "bank_name": "SEB"}
E2E = r"^ACC[0-9a-f]{32}$"


def subset(actual: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
  """toMatchObject on one level: the keys of `expected`, as `actual` has them."""
  return {k: actual.get(k) for k in expected}


def outcome(result: dict[str, Any]) -> tuple[Any, Any]:
  """toMatchObject({ ok, code })."""
  return result.get("ok"), result.get("code")


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def insert_invoice(
  session: AsyncSession,
  world: InvoiceWorld,
  *,
  status: str = "approved",
  currency: str = "SEK",
  remaining: str = "737.5",
  is_credit_note: bool = False,
) -> UUID:
  """Another invoice from the world's supplier (insertSupplierInvoice)."""
  supplier_id = await scalar(session, "SELECT supplier_id FROM supplier_invoices WHERE id = :id", id=world.invoice_id)
  invoice_id = uuid4()
  await run(
    session,
    """
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         subtotal, vat_amount, total, remaining_amount, status, currency, is_credit_note)
      VALUES (:id, :u, :c, :supplier, floor(random() * 1000000)::int, :number, '2026-09-20', '2026-10-20',
              590, 147.5, 737.5, CAST(:remaining AS numeric), :status, :currency, :credit)
    """,
    id=invoice_id,
    u=world.user_id,
    c=world.company_id,
    supplier=supplier_id,
    number=f"CD-{str(invoice_id)[:8]}",
    remaining=remaining,
    status=status,
    currency=currency,
    credit=is_credit_note,
  )
  return invoice_id


async def seed_payable(session: AsyncSession, **overrides: Any) -> InvoiceWorld:
  """seedPayable: a company, a bankgiro supplier, an approved 737.50 SEK invoice and the bank-connected 1930 account."""
  world = await seed_supplier_invoice(session)
  await run(session, "UPDATE cash_accounts SET source = 'enable_banking' WHERE id = :id", id=world.cash_account_id)
  if overrides:
    world = replace(world, invoice_id=await insert_invoice(session, world, **overrides))
  return world


def order_payload(
  world: InvoiceWorld,
  *,
  invoice_id: UUID | None = None,
  cash_account_id: UUID | None = None,
  amount: str = "737.5",
  currency: str = "SEK",
  idempotency_key: str | None = None,
  payee_source: str = "supplier",
  bankgiro: str = "50501055",
) -> dict[str, Any]:
  return {
    "supplier_invoice_id": invoice_id or world.invoice_id,
    "amount": Decimal(amount),
    "currency": currency,
    "requested_execution_date": "2026-10-20",
    "cash_account_id": cash_account_id or world.cash_account_id,
    "debtor_snapshot": DEBTOR,
    "payee_type": "bankgiro",
    "payee_bankgiro": bankgiro,
    "payee_name": "Derome Bygg AB",
    "payee_source": payee_source,
    # Ignored: the function derives the check itself.
    "payee_check": "known",
    "reference_type": "ocr",
    "reference": "4400112233",
    "idempotency_key": idempotency_key or str(uuid4()),
  }


async def create_orders(session: AsyncSession, world: InvoiceWorld, orders: list[dict[str, Any]], user_id: UUID | None = None) -> dict[str, Any]:
  """A service-role call: the route authenticated the user in code and passes them as the actor."""
  return await create_payment_orders(session, world.company_id, orders, user_id or world.user_id)


async def create_one_order(session: AsyncSession, world: InvoiceWorld) -> dict[str, Any]:
  result = await create_orders(session, world, [order_payload(world)])
  assert result["ok"] is True
  return result["orders"][0]


async def new_order(session: AsyncSession, world: InvoiceWorld, invoice_id: UUID | None = None) -> UUID:
  """The order a create_payment_orders call writes, for the cases that pin the triggers on it."""
  return (await create_order(session, replace(world, invoice_id=invoice_id or world.invoice_id), "737.5")).id


async def set_status(session: AsyncSession, order_id: UUID, status: str, extra: str = "") -> None:
  await run(session, f"UPDATE payment_orders SET status = :s {extra} WHERE id = :id", id=order_id, s=status)


async def count_orders(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT count(*)::int FROM payment_orders WHERE company_id = :c", c=company_id)


async def payee_check(session: AsyncSession, order_id: Any) -> str:
  return await scalar(session, "SELECT payee_check FROM payment_orders WHERE id = :id", id=order_id)


async def insert_file_batch(session: AsyncSession, world: InvoiceWorld, invoice_id: UUID, *, msg_prefix: str = "B", generated: bool = False) -> UUID:
  batch_id = uuid4()
  await run(
    session,
    """
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
      VALUES (:id, :c, :u, 'pain001', 737.5, 1, :msg, CAST(:debtor AS jsonb))
    """,
    id=batch_id,
    c=world.company_id,
    u=world.user_id,
    msg=f"ACCOUNTED-{msg_prefix}{str(batch_id)[:8]}",
    debtor=_json(DEBTOR),
  )
  await run(
    session,
    """
      INSERT INTO supplier_payment_batch_items
        (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name, reference_type, reference)
      VALUES (:b, :c, :invoice, 737.5, '2026-10-20', 'bankgiro', '50501055', 'Derome Bygg AB', 'ocr', '4400112233')
    """,
    b=batch_id,
    c=world.company_id,
    invoice=invoice_id,
  )
  if generated:
    await run(session, "UPDATE supplier_payment_batches SET file_generated_at = now(), download_count = 1 WHERE id = :id", id=batch_id)
  return batch_id


def _json(value: Any) -> str:
  return json.dumps(value, ensure_ascii=False)


class TestCreatePaymentOrders:
  @pytest.mark.needs_stub(CREATE)
  async def test_creates_a_draft_order_with_a_generated_end_to_end_id_and_a_created_event(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order = await create_one_order(session, world)
    assert order["status"] == "draft"
    assert re.match(E2E, order["end_to_end_id"])
    events = await rows(session, "SELECT event_type, to_status FROM payment_order_events WHERE payment_order_id = :id", id=order["id"])
    assert events == [{"event_type": "created", "to_status": "draft"}]

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_a_sandbox_company_even_when_called_directly(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    await run(
      session,
      """
        INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)
        ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true
      """,
      u=world.user_id,
      c=world.company_id,
    )
    result = await create_orders(session, world, [order_payload(world)])
    assert outcome(result) == (False, "sandbox")
    assert await count_orders(session, world.company_id) == 0

  @pytest.mark.needs_stub(CREATE)
  async def test_returns_the_existing_order_when_an_idempotency_key_is_replayed(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    payload = order_payload(world, idempotency_key="op-replay-1")
    first = await create_orders(session, world, [payload])
    second = await create_orders(session, world, [payload])
    assert first["ok"] is True
    assert second["ok"] is True
    assert len(second["orders"]) == 1
    assert second["orders"][0]["id"] == first["orders"][0]["id"]
    assert await count_orders(session, world.company_id) == 1

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_an_amount_above_what_remains_on_the_invoice(self, session: AsyncSession) -> None:
    world = await seed_payable(session, remaining="100")
    result = await create_orders(session, world, [order_payload(world, amount="737.5")])
    assert outcome(result) == (False, "amount_exceeds_remaining")

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_paid_invoices_and_credit_notes(self, session: AsyncSession) -> None:
    paid = await seed_payable(session, status="paid", remaining="0")
    paid_result = await create_orders(session, paid, [order_payload(paid, amount="1")])
    assert outcome(paid_result) == (False, "ineligible")

    # supplier_invoices_credit_note_not_payable keeps new credit notes out of the payable statuses; the RPC's own
    # credit-note check is the defense for rows that predate that NOT VALID constraint.
    credit = await seed_payable(session, is_credit_note=True, status="credited")
    credit_result = await create_orders(session, credit, [order_payload(credit)])
    assert outcome(credit_result) == (False, "ineligible")
    assert "credit_note" in _json(credit_result.get("details"))

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_paying_in_another_currency_than_the_invoice(self, session: AsyncSession) -> None:
    world = await seed_payable(session, currency="EUR")
    result = await create_orders(session, world, [order_payload(world, currency="SEK")])
    assert outcome(result) == (False, "currency_mismatch")

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_a_second_open_order_for_the_same_invoice(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    await create_one_order(session, world)
    again = await create_orders(session, world, [order_payload(world)])
    assert outcome(again) == (False, "already_in_payment")

  async def test_refuses_a_cash_account_from_another_company(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    other = await seed_company(session)
    foreign_account = await insert_cash_account(session, other.company_id, "1930")
    async with refused(session, "fk_payment_orders_cash_account"):
      await create_order(session, replace(world, cash_account_id=foreign_account), "737.5")

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_a_viewer_and_a_non_member(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    viewer = await insert_user(session)
    await insert_company_member(session, world.company_id, viewer, "viewer")
    with pytest.raises(Exception, match="no write role"):
      await create_orders(session, world, [order_payload(world)], viewer)
    stranger = await insert_user(session)
    with pytest.raises(Exception, match="no write role"):
      await create_orders(session, world, [order_payload(world)], stranger)

  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_an_idempotency_key_reused_for_another_invoice_and_a_key_used_twice_in_one_call(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    second_invoice = await insert_invoice(session, world)
    first = await create_orders(session, world, [order_payload(world, idempotency_key="key-a")])
    assert first["ok"] is True

    reused = await create_orders(session, world, [order_payload(world, invoice_id=second_invoice, idempotency_key="key-a")])
    assert outcome(reused) == (False, "idempotency_mismatch")

    twice = await create_orders(
      session,
      world,
      [order_payload(world, invoice_id=second_invoice, idempotency_key="key-b"), order_payload(world, invoice_id=uuid4(), idempotency_key="key-b")],
    )
    assert outcome(twice) == (False, "invalid_payload")


class TestThePayeeOfAnOrder:
  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_an_account_its_source_does_not_name_whatever_check_the_caller_claims(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    # The supplier card says 5050-1055; the caller claims 9999-9999 from the card and calls it known.
    result = await create_orders(session, world, [order_payload(world, bankgiro="99999999")])
    assert outcome(result) == (False, "payee_mismatch")
    # Nor may it claim the invoice states an account the invoice does not state.
    from_invoice = await create_orders(session, world, [order_payload(world, payee_source="invoice")])
    assert outcome(from_invoice) == (False, "payee_mismatch")
    assert await count_orders(session, world.company_id) == 0

  @pytest.mark.needs_stub(CREATE)
  async def test_calls_an_account_known_only_once_a_person_approved_an_order_to_it_that_reached_the_bank(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    first = await create_one_order(session, world)
    # The card's bankgiro was never confirmed by a payment: the payload's 'known' is ignored.
    assert await payee_check(session, first["id"]) == "new"

    # A person approved it, but it never reached the bank: that confirms nothing yet.
    await set_status(session, first["id"], "approved", ", approved_by = user_id, approved_at = now()")
    second = await create_one_order(session, replace(world, invoice_id=await insert_invoice(session, world)))
    assert await payee_check(session, second["id"]) == "new"

    # The bank holds its payment: the account a person approved is known.
    await set_status(session, first["id"], "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-known', submitted_at = now()")
    third = await create_one_order(session, replace(world, invoice_id=await insert_invoice(session, world)))
    assert await payee_check(session, third["id"]) == "known"

  @pytest.mark.needs_stub(CREATE)
  async def test_never_calls_an_account_known_from_an_order_no_person_approved_whatever_reached_the_bank(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    first = await create_one_order(session, world)
    await set_status(session, first["id"], "approved", ", approved_at = now()")
    await set_status(session, first["id"], "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-agent', submitted_at = now()")
    second = await create_one_order(session, replace(world, invoice_id=await insert_invoice(session, world)))
    assert await payee_check(session, second["id"]) == "new"

  @pytest.mark.needs_stub(CREATE)
  async def test_never_calls_an_account_known_from_a_payment_file_a_file_records_no_person_who_confirmed_it(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    earlier_invoice = await insert_invoice(session, world)
    await insert_file_batch(session, world, earlier_invoice, msg_prefix="K", generated=True)
    order = await create_one_order(session, world)
    assert await payee_check(session, order["id"]) == "new"

  @pytest.mark.needs_stub(CREATE)
  async def test_calls_it_changed_when_the_invoice_states_another_account_than_the_card_whichever_is_paid(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    await run(session, "UPDATE supplier_invoices SET payee_bankgiro = '5402-0102' WHERE id = :id", id=world.invoice_id)
    pay_card = await create_orders(session, world, [order_payload(world)])
    assert pay_card["ok"] is True
    assert pay_card["orders"][0]["payee_check"] == "changed"
    await set_status(session, pay_card["orders"][0]["id"], "cancelled", ", cancelled_at = now()")

    pay_invoice = await create_orders(session, world, [order_payload(world, payee_source="invoice", bankgiro="54020102")])
    assert pay_invoice["ok"] is True
    expected = {"payee_check": "changed", "payee_source": "invoice", "payee_bankgiro": "54020102"}
    assert subset(pay_invoice["orders"][0], expected) == expected


class TestAFileBatchAndABankPaymentNeverCoverTheSameInvoice:
  @pytest.mark.needs_stub(CREATE)
  async def test_refuses_an_order_for_an_invoice_in_an_open_file_batch(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    await insert_file_batch(session, world, world.invoice_id)
    result = await create_orders(session, world, [order_payload(world)])
    assert outcome(result) == (False, "in_payment_file")

  @pytest.mark.needs_stub(CREATE)
  async def test_allows_an_order_once_the_file_batch_is_cancelled(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    batch_id = await insert_file_batch(session, world, world.invoice_id)
    await run(session, "UPDATE supplier_payment_batches SET status = 'cancelled', cancelled_at = now() WHERE id = :id", id=batch_id)
    order = await create_one_order(session, world)
    assert order["status"] == "draft"

  async def test_refuses_a_file_batch_item_for_an_invoice_with_an_open_order(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    await new_order(session, world)
    async with refused(session, "already has an open bank payment"):
      await insert_file_batch(session, world, world.invoice_id)

  async def test_allows_a_file_batch_item_once_the_order_is_cancelled(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "cancelled")
    assert await insert_file_batch(session, world, world.invoice_id)


class TestPaymentOrderLifecycle:
  async def test_follows_draft_approved_submitted_awaiting_signature_accepted_executed(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "approved", ", approved_by = user_id, approved_at = now()")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-1'")
    await set_status(session, order_id, "awaiting_signature")
    await set_status(session, order_id, "accepted")
    await set_status(session, order_id, "executed", ", executed_at = now()")
    assert await scalar(session, "SELECT status FROM payment_orders WHERE id = :id", id=order_id) == "executed"

  async def test_refuses_skipping_approval_and_moving_out_of_a_final_status(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    async with refused(session, "cannot move to"):
      await set_status(session, order_id, "submitted", ", provider = 'open_payments'")
    await set_status(session, order_id, "cancelled", ", cancelled_at = now()")
    async with refused(session, "cannot move to"):
      await set_status(session, order_id, "draft")

  async def test_requires_a_provider_once_the_bank_has_the_payment(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "approved")
    async with refused(session, "payment_orders_provider_once_submitted"):
      await set_status(session, order_id, "submitted")

  async def test_freezes_the_instruction_after_draft_and_thaws_it_when_un_approved(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await run(session, "UPDATE payment_orders SET amount = 700 WHERE id = :id", id=order_id)

    await set_status(session, order_id, "approved")
    async with refused(session, "only change while the order is a draft"):
      await run(session, "UPDATE payment_orders SET amount = 600 WHERE id = :id", id=order_id)
    async with refused(session, "only change while the order is a draft"):
      await run(session, "UPDATE payment_orders SET payee_bankgiro = '9999999' WHERE id = :id", id=order_id)

    await set_status(session, order_id, "draft")
    await run(session, "UPDATE payment_orders SET amount = 600 WHERE id = :id", id=order_id)
    assert await scalar(session, "SELECT amount FROM payment_orders WHERE id = :id", id=order_id) == Decimal("600")

  async def test_keeps_identity_and_provider_ids_immutable(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    async with refused(session, "identity columns are immutable"):
      await run(session, "UPDATE payment_orders SET end_to_end_id = 'X' WHERE id = :id", id=order_id)

    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-2'")
    async with refused(session, "written once"):
      await run(session, "UPDATE payment_orders SET provider_payment_id = 'op-pay-3' WHERE id = :id", id=order_id)

  async def _submitted_with_payment_row(self, session: AsyncSession, world: InvoiceWorld, order_id: UUID) -> UUID:
    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-4'")
    payment_row_id = uuid4()
    await run(
      session,
      """
        INSERT INTO supplier_invoice_payments (id, supplier_invoice_id, payment_date, amount, currency, company_id, user_id)
        VALUES (:id, :invoice, '2026-10-20', 737.5, 'SEK', :c, :u)
      """,
      id=payment_row_id,
      invoice=world.invoice_id,
      c=world.company_id,
      u=world.user_id,
    )
    return payment_row_id

  async def test_accepts_settlement_only_on_an_executed_order(self, session: AsyncSession) -> None:
    """The CHECK half of 'accepts settlement only on an executed order, and an executed unmatched order still blocks a
    new one'; the blocking half is the RPC's already_in_payment, in the needs_stub test below."""
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    payment_row_id = await self._submitted_with_payment_row(session, world, order_id)
    async with refused(session, "payment_orders_settlement_only_when_executed"):
      await run(session, "UPDATE payment_orders SET supplier_invoice_payment_id = :p WHERE id = :id", id=order_id, p=payment_row_id)

    await set_status(session, order_id, "executed", ", executed_at = now()")
    await run(session, "UPDATE payment_orders SET supplier_invoice_payment_id = :p, matched_at = now() WHERE id = :id", id=order_id, p=payment_row_id)
    assert await scalar(session, "SELECT supplier_invoice_payment_id FROM payment_orders WHERE id = :id", id=order_id) == payment_row_id

  @pytest.mark.needs_stub(CREATE)
  async def test_an_executed_unmatched_order_still_blocks_a_new_one(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order = await create_one_order(session, world)
    payment_row_id = await self._submitted_with_payment_row(session, world, order["id"])
    async with refused(session, "payment_orders_settlement_only_when_executed"):
      await run(session, "UPDATE payment_orders SET supplier_invoice_payment_id = :p WHERE id = :id", id=order["id"], p=payment_row_id)

    await set_status(session, order["id"], "executed", ", executed_at = now()")
    blocked = await create_orders(session, world, [order_payload(world, amount="10")])
    assert outcome(blocked) == (False, "already_in_payment")

    await run(session, "UPDATE payment_orders SET supplier_invoice_payment_id = :p, matched_at = now() WHERE id = :id", id=order["id"], p=payment_row_id)
    following = await create_orders(session, world, [order_payload(world, amount="10")])
    assert following["ok"] is True

  async def test_keeps_an_order_whose_bank_outcome_is_unknown_open_until_its_debit_or_a_person_resolves_it(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', submitted_at = now()")
    # Only a submitted order without a payment id can carry the marker.
    async with refused(session, "payment_orders_outcome_unknown_scope"):
      await run(session, "UPDATE payment_orders SET provider_payment_id = 'x', outcome_unknown_at = now() WHERE id = :id", id=order_id)
    await run(session, "UPDATE payment_orders SET outcome_unknown_at = now() WHERE id = :id", id=order_id)

    for to in ("failed", "approved"):
      async with refused(session, "outcome is unknown"):
        await run(session, "UPDATE payment_orders SET status = :to, outcome_unknown_at = NULL, batch_id = NULL WHERE id = :id", id=order_id, to=to)
    async with refused(session, "outcome is unknown"):
      await run(session, "UPDATE payment_orders SET status = 'cancelled', outcome_unknown_at = NULL, cancelled_at = now() WHERE id = :id", id=order_id)
    async with refused(session, "cleared only together with the bank's payment id"):
      await run(session, "UPDATE payment_orders SET outcome_unknown_at = NULL WHERE id = :id", id=order_id)

    # A person who confirms the payment never reached the bank may cancel it.
    await run(
      session,
      "UPDATE payment_orders SET status = 'cancelled', outcome_unknown_at = NULL, cancelled_at = now(), cancelled_by = :u WHERE id = :id",
      id=order_id,
      u=world.user_id,
    )
    assert await scalar(session, "SELECT status FROM payment_orders WHERE id = :id", id=order_id) == "cancelled"

  async def test_goes_back_to_approved_only_when_the_bank_holds_nothing_for_the_order(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', provider_payment_id = 'op-pay-9', submitted_at = now()")

    async def release() -> None:
      await run(session, "UPDATE payment_orders SET status = 'approved', provider_payment_id = NULL, batch_id = NULL WHERE id = :id", id=order_id)

    async def bank_cancelled(payment_id: str) -> None:
      await run(
        session,
        """
          INSERT INTO payment_order_events (company_id, payment_order_id, event_type, detail)
          VALUES (:c, :id, 'provider_cancelled', CAST(:detail AS jsonb))
        """,
        c=world.company_id,
        id=order_id,
        detail=_json({"provider_payment_id": payment_id}),
      )

    async with refused(session, "bank holds no payment"):
      await run(session, "UPDATE payment_orders SET status = 'approved' WHERE id = :id", id=order_id)
    # Without the bank's confirmed cancel of exactly this payment the id stays.
    async with refused(session, "cleared only after the bank confirmed its cancel"):
      await release()
    await bank_cancelled("op-pay-other")
    async with refused(session, "cleared only after the bank confirmed its cancel"):
      await release()
    await bank_cancelled("op-pay-9")
    await release()
    row = (await rows(session, "SELECT status, provider_payment_id, submitted_at FROM payment_orders WHERE id = :id", id=order_id))[0]
    assert subset(row, {"status": 0, "provider_payment_id": 0}) == {"status": "approved", "provider_payment_id": None}
    # The claim is remembered: an order that was sent to a bank is kept.
    assert row["submitted_at"] is not None

  async def test_starts_a_create_only_on_a_claimed_order_the_bank_holds_nothing_for_and_moves_nothing_while_it_runs(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)

    async def update(assignments: str) -> None:
      await run(session, f"UPDATE payment_orders SET {assignments} WHERE id = :id", id=order_id)

    async with refused(session, "a create starts only on a claimed order"):
      await update("create_started_at = now()")

    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', submitted_at = now()")
    await update("create_started_at = now()")

    # While the bank is being asked, nothing releases, cancels or re-signs the order.
    for move in (
      "status = 'approved', batch_id = NULL",
      "status = 'cancelled', cancelled_at = now(), cancelled_by = user_id",
      "status = 'failed'",
      "create_started_at = now() - interval '1 minute'",
    ):
      async with refused(session, "nothing moves an order while its create is in flight"):
        await update(move)
    # It ends only with what the bank answered.
    async with refused(session, "ends only with what the bank answered"):
      await update("create_started_at = NULL")
    async with refused(session, "ends only with what the bank answered"):
      await update("create_started_at = NULL, status = 'approved', batch_id = NULL")
    await update("create_started_at = NULL, provider_payment_id = 'op-pay-wa1'")
    assert await rows(session, "SELECT create_started_at, provider_payment_id FROM payment_orders WHERE id = :id", id=order_id) == [
      {"create_started_at": None, "provider_payment_id": "op-pay-wa1"}
    ]

  async def test_ends_a_create_with_a_refusal_a_failure_before_sending_or_an_unknown_outcome(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    ids: list[UUID] = []
    for i in range(3):
      order_id = await new_order(session, world, world.invoice_id if i == 0 else await insert_invoice(session, world))
      await set_status(session, order_id, "approved")
      await set_status(session, order_id, "submitted", ", provider = 'open_payments', submitted_at = now()")
      await run(session, "UPDATE payment_orders SET create_started_at = now() WHERE id = :id", id=order_id)
      ids.append(order_id)
    refused_id, not_sent, unknown = ids
    await run(session, "UPDATE payment_orders SET create_started_at = NULL, status = 'failed', provider_error_code = 'FORMAT_ERROR' WHERE id = :id", id=refused_id)
    await run(session, "UPDATE payment_orders SET create_started_at = NULL, status = 'approved', provider_error_code = 'RATE_LIMITED' WHERE id = :id", id=not_sent)
    await run(
      session, "UPDATE payment_orders SET create_started_at = NULL, outcome_unknown_at = now(), provider_error_code = 'TIMEOUT' WHERE id = :id", id=unknown
    )
    found = await rows(
      session,
      "SELECT id, status, create_started_at, outcome_unknown_at IS NOT NULL AS unknown FROM payment_orders WHERE id = ANY(:ids)",
      ids=ids,
    )
    assert {r["id"]: (r["status"], r["create_started_at"], r["unknown"]) for r in found} == {
      refused_id: ("failed", None, False),
      not_sent: ("approved", None, False),
      unknown: ("submitted", None, True),
    }

  async def test_cancels_a_claimed_order_without_a_payment_id_only_for_a_person_once_its_outcome_is_unknown(self, session: AsyncSession) -> None:
    world = await seed_payable(session)
    order_id = await new_order(session, world)
    await set_status(session, order_id, "approved")
    await set_status(session, order_id, "submitted", ", provider = 'open_payments', submitted_at = now()")

    async def cancel(extra: str) -> None:
      await run(session, f"UPDATE payment_orders SET status = 'cancelled', cancelled_at = now() {extra} WHERE id = :id", id=order_id)

    # Its create may be on its way to the bank: even a person cannot cancel it yet.
    async with refused(session, "cancelled only by a person, once its bank outcome is unknown"):
      await cancel(", cancelled_by = user_id")
    await run(session, "UPDATE payment_orders SET outcome_unknown_at = now() WHERE id = :id", id=order_id)
    async with refused(session, "outcome is unknown"):
      await cancel(", outcome_unknown_at = NULL")
    await cancel(", outcome_unknown_at = NULL, cancelled_by = user_id")
    assert await scalar(session, "SELECT status FROM payment_orders WHERE id = :id", id=order_id) == "cancelled"


async def insert_signing(session: AsyncSession, company_id: UUID, user_id: UUID, target: str, order_count: int) -> UUID:
  batch_id = uuid4()
  await run(
    session,
    """
      INSERT INTO payment_order_batches (id, company_id, user_id, provider, signing_target, order_count, total_amount, currency)
      VALUES (:id, :c, :u, 'open_payments', :target, :n, 1000, 'SEK')
    """,
    id=batch_id,
    c=company_id,
    u=user_id,
    target=target,
    n=order_count,
  )
  return batch_id


class TestPaymentOrderBatches:
  async def test_keeps_a_basket_for_several_orders_and_a_payment_signing_for_exactly_one(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "basket_needs_orders"):
      await insert_signing(session, s.company_id, s.user_id, "basket", 1)
    async with refused(session, "single_payment"):
      await insert_signing(session, s.company_id, s.user_id, "payment", 2)
    assert await insert_signing(session, s.company_id, s.user_id, "basket", 2)
    assert await insert_signing(session, s.company_id, s.user_id, "payment", 1)

  async def test_records_a_payment_recreated_after_an_expired_signing_and_still_refuses_an_event_type_it_does_not_know(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    batch_id = await insert_signing(session, s.company_id, s.user_id, "basket", 2)

    async def insert(event_type: str) -> None:
      await run(
        session,
        """
          INSERT INTO payment_order_events (company_id, batch_id, event_type, detail)
          VALUES (:c, :b, :t, '{"previous_batch_id": "00000000-0000-0000-0000-000000000000", "previous_provider_payment_id": "op-pay-1"}'::jsonb)
        """,
        c=s.company_id,
        b=batch_id,
        t=event_type,
      )

    await insert("recreated_after_expired_signing")
    async with refused(session, "payment_order_events_event_type_check"):
      await insert("recreated")
    previous = await rows(
      session,
      """
        SELECT detail ->> 'previous_provider_payment_id' AS previous FROM payment_order_events
        WHERE batch_id = :b AND event_type = 'recreated_after_expired_signing'
      """,
      b=batch_id,
    )
    assert previous == [{"previous": "op-pay-1"}]

  async def test_lets_an_abandoned_signing_start_again_writes_the_basket_id_once_and_ends_in_final_statuses(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    batch_id = await insert_signing(session, s.company_id, s.user_id, "basket", 2)

    async def update(assignments: str) -> None:
      await run(session, f"UPDATE payment_order_batches SET {assignments} WHERE id = :id", id=batch_id)

    await update("provider_batch_id = 'basket-1', status = 'awaiting_signature', provider_authorisation_id = 'auth-1'")
    await update("status = 'created'")
    await update("status = 'awaiting_signature', provider_authorisation_id = 'auth-2'")
    async with refused(session, "written once"):
      await update("provider_batch_id = 'basket-2'")
    await update("status = 'signed', signed_at = now()")
    async with refused(session, "cannot move to"):
      await update("status = 'created'")
    async with refused(session, "immutable"):
      await update("order_count = 3")
