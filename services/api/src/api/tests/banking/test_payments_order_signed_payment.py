"""Port of src/lib/payments/orders/__tests__/signed-payment.test.ts (23): the payment the bank holds for a supplier invoice, over real
orders. Not ported: 'reads in slices of ID_READ_CHUNK ids' (the ids are one bound array). The SIGNED_PAYMENT_ORDER_STATUSES cases are pure.
The published warning schema is the v1 API's (ResponseWarningSchema of src/lib/api/v1/registry.ts, a later module): its field names are
pinned here."""

import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.format import format_currency
from api.common.structured_errors import get_error_entry
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.payment_prepare_world import PrepareWorld
from api.tests.fixtures.payment_orders import InvoiceWorld, create_order
from api.transactions.payments.order_bank_held_codes import BANK_PAYMENT_CHECK_FAILED_WARNING, SIGNED_BANK_PAYMENT_WARNING, UNSIGNED_BANK_PAYMENT_WARNING
from api.transactions.payments.order_signed_payment import (
  BankHeldPayment,
  bank_held_by_invoice,
  bank_held_payment_warning,
  check_bank_held_payments,
  find_bank_held_payments,
  find_signed_bank_payment,
  signed_bank_payment_details,
  with_bank_held_payment_warnings,
)
from api.transactions.payments.order_status import PAYMENT_ORDER_STATUSES, SIGNED_PAYMENT_ORDER_STATUSES, is_open_payment_order
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

ORDER_ROW = {
  "id": "order-1",
  "supplier_invoice_id": "si-1",
  "status": "accepted",
  "day": "2026-12-01",
  "amount": Decimal("12500"),
  "currency": "SEK",
  "payee_name": "Leverantören AB",
  "supplier_invoice_number": "F-1001",
}
SIGNED: BankHeldPayment = {
  "supplier_invoice_id": "si-1",
  "supplier_invoice_number": "F-1001",
  "payment_order_id": "order-1",
  "status": "accepted",
  "signed": True,
  "requested_execution_date": "2026-12-01",
  "amount": Decimal("12500"),
  "currency": "SEK",
  "payee_name": "Leverantören AB",
}
UNSIGNED: BankHeldPayment = {**SIGNED, "status": "submitted", "signed": False}
PUBLISHED_WARNING_FIELDS = {"code", "message_sv", "message_en", "remediation", "payment_order_id", "supplier_invoice_id", "details"}


class World(PrepareWorld):
  async def held(self, invoice: str, status: str, *, minutes: int = 0) -> str:
    """An order of 737.50 kr for the invoice in the state the case needs, made `minutes` after the others."""
    order = (await create_order(self.session, InvoiceWorld(self.user, self.company, UUID(invoice), self.account), "737.5")).id
    created = datetime.fromisoformat("2026-10-01T08:00:00+00:00") + timedelta(minutes=minutes)
    await self.change(
      "payment_orders", order, {"status": status, "provider": "open_payments", "created_at": created, "requested_execution_date": date(2026, 10, 30)}
    )
    return str(order)

  @asynccontextmanager
  async def unread(self) -> AsyncIterator[None]:
    async with failing_statement(self.session, "FROM payment_orders"):
      yield


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = await World.build(session, company, user, monkeypatch)
  assert isinstance(world, World)
  return world


class TestSiBankPaymentUnderWay:
  def test_names_the_way_out_once_the_money_has_left_not_only_the_cancel(self) -> None:
    # A verifikat booked from the order's own bank row is refused on the link, and by then the bank refuses a cancel: the text must name
    # what still works.
    entry = get_error_entry("SI_BANK_PAYMENT_UNDER_WAY")
    assert entry is not None and entry.remediation is not None
    assert "koppla bankraden till fakturan" in entry.message_sv
    assert "match the bank row to the invoice" in entry.message_en
    assert "storno_existing" in str(entry.remediation)


@pytest.mark.asyncio
class TestFindSignedBankPayment:
  async def test_asks_for_the_invoices_orders_that_are_signed_or_being_signed_inside_the_company(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    assert await find_signed_bank_payment(world.session, world.company, invoice) is None
    order = await world.held(invoice, "draft")
    for status in ("draft", "approved", "submitted", "executed", "cancelled"):
      await world.change("payment_orders", UUID(order), {"status": status})
      assert await find_signed_bank_payment(world.session, world.company, invoice) is None, status
    for status in ("awaiting_signature", "awaiting_second_signer", "accepted"):
      await world.change("payment_orders", UUID(order), {"status": status})
      found = await find_signed_bank_payment(world.session, world.company, invoice)
      assert found == {"id": order, "status": status, "requested_execution_date": "2026-10-30"}
      assert await find_signed_bank_payment(world.session, uuid4(), invoice) is None
      assert await find_signed_bank_payment(world.session, world.company, uuid4()) is None

  async def test_answers_the_newest_such_order(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    async with replica(world.session):
      await world.session.execute(text("DROP INDEX IF EXISTS uq_payment_orders_open_per_supplier_invoice"))
    newest = await world.held(invoice, "accepted", minutes=5)
    await world.held(invoice, "awaiting_signature")
    found = await find_signed_bank_payment(world.session, world.company, invoice)
    assert found is not None
    assert signed_bank_payment_details(found) == {
      "payment_order_id": newest,
      "payment_order_status": "accepted",
      "requested_execution_date": "2026-10-30",
    }

  async def test_raises_when_the_orders_cannot_be_read_a_guard_never_passes_on_a_failed_read(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    async with world.unread():
      with pytest.raises(DBAPIError, match="boom"):
        async with world.session.begin_nested():
          await find_signed_bank_payment(world.session, world.company, invoice)


class TestSignedPaymentOrderStatuses:
  def test_is_the_open_states_the_bank_pays_without_anyone_acting_again(self) -> None:
    signed = {"awaiting_signature", "awaiting_second_signer", "accepted"}
    assert {status for status in PAYMENT_ORDER_STATUSES if status in SIGNED_PAYMENT_ORDER_STATUSES} == signed

  def test_is_a_subset_of_the_open_orders(self) -> None:
    for status in SIGNED_PAYMENT_ORDER_STATUSES:
      assert is_open_payment_order({"status": status, "supplier_invoice_payment_id": None})
    for status in ("failed", "rejected", "cancelled", "executed", "draft", "approved", "submitted"):
      assert status not in SIGNED_PAYMENT_ORDER_STATUSES


async def statuses_the_trigger_leaves_to_the_bank(session: AsyncSession) -> list[str]:
  """The statuses cancel_open_payment_orders_for_closed_invoice leaves to the bank when an invoice closes: it records invoice_closed on
  them and cancels none."""
  source = str(await session.scalar(text("SELECT prosrc FROM pg_proc WHERE proname = 'cancel_open_payment_orders_for_closed_invoice'")))
  recorded = re.search(r"po\.status IN \(([^)]*)\)", source[source.index("'invoice_closed'") :])
  assert recorded is not None
  return re.findall(r"'(\w+)'", recorded.group(1))


@pytest.mark.asyncio
class TestFindBankHeldPayments:
  async def test_asks_for_the_orders_the_bank_holds_the_statuses_the_closed_invoice_trigger_leaves_to_the_bank(self, world: World) -> None:
    held = await statuses_the_trigger_leaves_to_the_bank(world.session)
    # Unsigned at the bank, or signed (or being signed): never a draft, an approved or a closed order.
    assert held == ["submitted", *SIGNED_PAYMENT_ORDER_STATUSES]
    invoice = await world.invoice("F-1")
    order = await world.held(invoice, "draft")
    for status in PAYMENT_ORDER_STATUSES:
      await world.change("payment_orders", UUID(order), {"status": status})
      found = await find_bank_held_payments(world.session, world.company, [invoice, str(uuid4()), invoice])
      assert list(found) == ([invoice] if status in held else []), status
      assert await find_bank_held_payments(world.session, uuid4(), [invoice]) == {}

  async def test_reads_nothing_for_no_invoices(self, world: World) -> None:
    async with world.unread():
      assert await find_bank_held_payments(world.session, world.company, []) == {}

  async def test_answers_each_order_by_its_invoice_signed_or_not_its_day_amount_and_payee(self, world: World) -> None:
    a, b = await world.invoice("F-1001"), await world.invoice("F-1002")
    signed, unsigned = await world.held(a, "accepted"), await world.held(b, "submitted")
    held = await find_bank_held_payments(world.session, world.company, [a, b])
    common = {"requested_execution_date": "2026-10-30", "amount": Decimal("737.50"), "currency": "SEK", "payee_name": "Derome Bygg AB"}
    assert held == {
      a: {"supplier_invoice_id": a, "supplier_invoice_number": "F-1001", "payment_order_id": signed, "status": "accepted", "signed": True, **common},
      b: {"supplier_invoice_id": b, "supplier_invoice_number": "F-1002", "payment_order_id": unsigned, "status": "submitted", "signed": False, **common},
    }

  async def test_answers_the_signed_order_when_an_invoice_has_two_it_is_the_one_that_still_executes(self) -> None:
    newest_first = [{**ORDER_ROW, "id": "order-new", "status": "submitted"}, ORDER_ROW, {**ORDER_ROW, "id": "order-old", "status": "awaiting_second_signer"}]
    assert bank_held_by_invoice(newest_first) == {"si-1": SIGNED}

  async def test_raises_when_the_orders_cannot_be_read_a_read_that_did_not_run_never_answers_none(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    async with world.unread():
      with pytest.raises(DBAPIError, match="boom"):
        async with world.session.begin_nested():
          await find_bank_held_payments(world.session, world.company, [invoice])


class TestBankHeldPaymentWarning:
  def every(self) -> list[Mapping[str, str]]:
    return [bank_held_payment_warning(SIGNED, "bank_row"), bank_held_payment_warning(SIGNED, "other"),
            bank_held_payment_warning(UNSIGNED, "bank_row"), bank_held_payment_warning(UNSIGNED, "other")]  # fmt: skip

  def test_a_signed_payment_beside_a_bank_row_its_amount_and_day_and_both_ways_out(self) -> None:
    warning, amount = bank_held_payment_warning(SIGNED, "bank_row"), format_currency(Decimal(12500), "SEK")
    assert warning["code"] == SIGNED_BANK_PAYMENT_WARNING
    # Signed or being signed, in the refusal's words: awaiting_signature and awaiting_second_signer are not fully signed yet.
    assert warning["message_sv"] == (
      f"Leverantörsfaktura F-1001 har en betalning på {amount} via banken som är signerad eller signeras just nu, med betalningsdag 2026-12-01. "
      + "Är den här bankraden inte den betalningen betalar banken ändå: avbryt betalningen under Betalningar eller i banken, eller välj en annan rad."
    )
    assert warning["message_en"] == (
      f"Supplier invoice F-1001 has a bank payment of {amount} that is signed or being signed, with payment date 2026-12-01. "
      + "If this bank row is not that payment, the bank pays anyway: cancel the payment under Payments or in the bank, or pick another row."
    )
    entry = get_error_entry("SI_BANK_PAYMENT_UNDER_WAY")
    assert entry is not None
    assert "signerad eller signeras just nu" in entry.message_sv and "signed or being signed" in entry.message_en

  def test_names_the_order_and_its_invoice_so_a_client_can_cancel_it(self) -> None:
    assert {(w["payment_order_id"], w["supplier_invoice_id"]) for w in self.every()} == {("order-1", "si-1")}

  def test_carries_only_fields_the_published_warning_schema_declares(self) -> None:
    for warning in self.every():
      assert set(warning) <= PUBLISHED_WARNING_FIELDS

  def test_a_signed_payment_beside_a_payment_registered_by_hand_cancel_it_first_or_match_its_debit(self) -> None:
    warning = bank_held_payment_warning(SIGNED, "other")
    assert warning["code"] == SIGNED_BANK_PAYMENT_WARNING
    assert "med betalningsdag 2026-12-01. Banken genomför den ändå: avbryt den under Betalningar först" in warning["message_sv"]
    assert "with payment date 2026-12-01. The bank makes it anyway: cancel it under Payments first" in warning["message_en"]

  def test_an_unsigned_payment_no_money_leaves_and_the_bank_is_asked_to_cancel_it_whatever_the_way(self) -> None:
    for warning in self.every()[2:]:
      assert warning["code"] == UNSIGNED_BANK_PAYMENT_WARNING
      assert warning["message_sv"] == (
        f"Leverantörsfaktura F-1001 har en osignerad betalning på {format_currency(Decimal(12500), 'SEK')} hos banken. "
        + "Utan signering går inga pengar, och banken ombeds sedan att avbryta den."
      )
      assert "No money leaves without a signature, and the bank is then asked to cancel it." in warning["message_en"]

  def test_names_an_invoice_without_a_number_as_the_invoice(self) -> None:
    for number in ("  ", None):
      warning = bank_held_payment_warning({**SIGNED, "supplier_invoice_number": number}, "bank_row")
      assert warning["message_sv"].startswith("Fakturan har en betalning på")
      assert warning["message_en"].startswith("The invoice has a bank payment of")

  def test_writes_no_en_or_em_dash_in_either_language(self) -> None:
    for warning in self.every():
      assert not re.search("[\u2013\u2014]", warning["message_sv"] + warning["message_en"])


@pytest.mark.asyncio
class TestCheckBankHeldPayments:
  async def test_says_nothing_when_the_bank_holds_no_payment_for_the_invoices(self, world: World) -> None:
    check = await check_bank_held_payments(world.session, world.company, [await world.invoice("F-1")], "bank_row")
    assert (check.payments, check.warnings, check.failed) == ([], [], False)

  async def test_one_warning_per_payment_in_the_order_the_invoices_were_given(self, world: World) -> None:
    a, b, none = await world.invoice("F-1"), await world.invoice("F-2"), await world.invoice("F-3")
    signed, unsigned = await world.held(a, "accepted", minutes=5), await world.held(b, "submitted")
    check = await check_bank_held_payments(world.session, world.company, [b, none, a], "bank_row")
    assert check.failed is False
    assert [p["payment_order_id"] for p in check.payments] == [unsigned, signed]
    assert check.warnings == [bank_held_payment_warning(p, "bank_row") for p in check.payments]
    assert [w["code"] for w in check.warnings] == [UNSIGNED_BANK_PAYMENT_WARNING, SIGNED_BANK_PAYMENT_WARNING]

  async def test_a_failed_read_is_a_warning_of_its_own_never_a_clean_check_and_nothing_is_refused(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    async with world.unread():
      check = await check_bank_held_payments(world.session, world.company, [invoice], "other")
    assert (check.failed, check.payments, "boom" in str(check.error)) == (True, [], True)
    [warning] = check.warnings
    # About no order and no invoice in particular.
    assert set(warning) == {"code", "message_sv", "message_en"}
    assert warning["code"] == BANK_PAYMENT_CHECK_FAILED_WARNING
    assert "Betalningar" in warning["message_sv"] and "Payments" in warning["message_en"]

  async def test_an_outcome_carries_the_warnings_in_its_preview_or_beside_the_answer_and_a_refusal_stays(self, world: World) -> None:
    invoice = await world.invoice("F-1")
    clean = await check_bank_held_payments(world.session, world.company, [invoice], "other")
    await world.held(invoice, "accepted")
    check = await check_bank_held_payments(world.session, world.company, [invoice], "other")
    earlier: dict[str, Any] = {"code": "EARLIER"}
    dry = with_bank_held_payment_warnings(OperationOutcome(ok=True, dry_run=True, preview={"x": 1, "warnings": [earlier]}), check)
    assert dry.preview == {"x": 1, "bank_payments": check.payments, "warnings": [earlier, *check.warnings]}
    written = OperationOutcome(ok=True, data={"id": 1})
    assert with_bank_held_payment_warnings(written, check).warnings == check.warnings
    assert with_bank_held_payment_warnings(written, clean) is written
    refusal = OperationOutcome(ok=False, code="X")
    assert with_bank_held_payment_warnings(refusal, check) is refusal
