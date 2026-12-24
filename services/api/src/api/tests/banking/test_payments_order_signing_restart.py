"""Ports of src/lib/payments/orders/__tests__/signing.test.ts: signing again (restartPaymentSigning), the recreate after an expired BankID,
and an order that moves while BankID starts. Real orders, signings and RPCs; only the bank is a fake
(test_payments_order_signing_start has the start)."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.payment_order_world import minutes_ago
from api.tests.banking.payment_provider_fake import Provider
from api.tests.banking.payment_signing_world import (
  KEPT_PSU,
  PRODUCT,
  RCVD,
  SIGNER,
  SIGNER_NUMBER,
  SPARBANK,
  SigningWorld,
  bank_error,
  code_of,
  picked,
  signing_world,
  started,
)
from api.transactions.payments import order_signing
from api.transactions.payments.order_lifecycle import cancel_payment_order
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIRST_PAYMENT = {"kind": "payment", "providerPaymentId": "pay-1", "product": PRODUCT}
NEEDS_SIGNING = {"outcome": "needs_authorisation", "providerStatus": "RCVD"}
TOO_LATE = {"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True}
FORMAT_ERROR = bank_error("FORMAT_ERROR", 400, message="format")


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
  return await signing_world(session, company, user, monkeypatch)


def ways_signed(bank: Provider) -> list[tuple[Any, ...]]:
  return [args[1:] for args in bank.asked("start_signing")]


class TestRestartPaymentSigning:
  async def test_starts_the_same_signing_again(self, world: SigningWorld) -> None:
    batch, orders = await world.signing({}, {})
    bank = world.signs()
    result = await world.restart(batch)
    assert result.ok
    assert picked(result.data, "batch_id", "status") == (str(batch), "awaiting_signature")
    assert bank.asked("create_signing_basket") == []
    assert ways_signed(bank) == [({"kind": "basket", "providerBasketId": "basket-old"}, "qr", None)]
    assert await world.statuses(orders) == ["awaiting_signature", "awaiting_signature"]

  async def test_never_signs_the_same_signing_again_for_an_invoice_paid_meanwhile(self, world: SigningWorld) -> None:
    batch, (_, two) = await world.signing({}, {})

    async def paid_while_read(*_: Any) -> dict[str, Any]:
      # After the restart looked at the invoices: only the database's re-check under lock sees it.
      await world.close_invoice(two)
      return RCVD

    bank = world.signs(get_payment_state=paid_while_read)
    result = await world.restart(batch)
    assert code_of(result) == (False, "PAYMENT_ORDERS_INELIGIBLE")
    assert result.details["rebatch_code"] == "ineligible"
    assert [d["id"] for d in result.details["rebatch_details"]] == [str(two)]
    assert bank.asked("start_signing") == []

  async def test_signs_the_payments_still_waiting_in_a_new_signing_when_an_order_dropped_out(self, world: SigningWorld) -> None:
    batch, (one, _) = await world.signing({}, {"status": "cancelled"})
    bank = world.signs()
    result = await world.restart(batch)
    assert result.ok
    assert result.data["batch_id"] != str(batch)
    assert str((await world.row(one))["batch_id"]) == result.data["batch_id"]
    assert ways_signed(bank) == [(FIRST_PAYMENT, "qr", None)]
    assert bank.asked("create_payment") == bank.asked("create_signing_basket") == []

  async def test_sends_the_kept_psu_id_on_the_restart_and_keeps_it_for_a_new_signing_over_the_same_payments(self, world: SigningWorld) -> None:
    batch, _ = await world.signing({}, {"status": "cancelled"})
    await world.keep(batch)
    bank = world.signs()
    # The person typed another number: the payments were created with the kept one, which goes.
    result = await world.restart(batch)
    assert result.ok
    [(read_as, payment, product)] = bank.asked("get_payment_state")
    assert (*picked(read_as, "signerPersonalNumber", "psuIpAddress"), payment, product) == (KEPT_PSU, "203.0.113.10", "pay-1", PRODUCT)
    assert bank.asked("start_signing")[0][0]["signerPersonalNumber"] == KEPT_PSU
    assert result.data["batch_id"] != str(batch)
    assert await world.kept(result.data["batch_id"]) == (KEPT_PSU, "203.0.113.10")

  async def test_keeps_the_restarting_persons_ip_address_for_the_same_signing_too(self, world: SigningWorld) -> None:
    # A signing started before the address was kept has none: SEB and Länsförsäkringar refuse the sync's status reads without one.
    batch, _ = await world.signing({}, {})
    await world.keep(batch)
    kept_at_start = []

    async def start(*_: Any) -> dict[str, Any]:
      kept_at_start.append(await world.kept(batch))
      return started()

    world.signs(start_signing=start)
    result = await world.restart(batch)
    assert result.ok
    assert result.data["batch_id"] == str(batch)
    assert kept_at_start == [(KEPT_PSU, "203.0.113.10")]

  async def test_keeps_nothing_for_a_restart_whose_payments_have_no_kept_psu_id(self, world: SigningWorld) -> None:
    batch, _ = await world.signing({}, {})
    world.signs()
    assert (await world.restart(batch)).ok
    assert await world.kept(batch) == (None, None)

  async def test_signs_nothing_while_a_create_of_the_signing_has_not_ended(self, world: SigningWorld) -> None:
    batch, _ = await world.signing({}, {"provider_payment_id": None, "create_started_at": minutes_ago(1)})
    bank = world.signs()
    assert code_of(await world.restart(batch)) == (False, "PAYMENT_ORDER_CREATE_IN_PROGRESS")
    assert bank.calls == []

  async def test_reads_each_payment_first_the_bank_cancelled_one_and_executed_another(self, world: SigningWorld) -> None:
    batch, (one, two) = await world.signing({}, {})
    cancelled = {"providerStatus": "CANC", "status": "cancelled", "messages": []}
    executed = {"providerStatus": "ACSC", "status": "executed", "messages": []}
    world.signs(get_payment_state=[cancelled, executed])
    assert code_of(await world.restart(batch)) == (False, "PAYMENT_SIGNING_NOTHING_TO_SIGN")
    assert await world.named(one, "released") == [{"reason": "BANK_REPORTS_CANCELLED", "cancelled_payment_id": "pay-1"}]
    assert picked(await world.row(one), "status", "provider_status") == ("approved", "CANC")
    assert picked(await world.row(two), "status", "provider_status") == ("executed", "ACSC")
    assert [s["id"] for s in await world.signings()] == [batch]

  async def test_holds_the_signing_when_a_payment_status_cannot_be_read(self, world: SigningWorld) -> None:
    batch, orders = await world.signing({}, {})
    bank = world.signs(get_payment_state=bank_error("TIMEOUT", unknown=True))
    result = await world.restart(batch)
    assert code_of(result) == (False, "PAYMENT_PROVIDER_UNAVAILABLE")
    assert result.details["payment_order_id"] == str(orders[0])
    assert await world.statuses(orders) == ["submitted", "submitted"]
    assert bank.asked("start_signing") == []

  async def test_tells_the_bank_which_sparbank_and_which_account_context_the_paying_account_has(self, world: SigningWorld) -> None:
    batch, (order,) = await world.signing({})
    await world.pays_from(order, SPARBANK)
    bank = world.signs(get_payment_state=bank_error("TIMEOUT", unknown=True))
    await world.restart(batch)
    [(party, payment, product)] = bank.asked("get_payment_state")
    assert picked(party, "debtorBic", "affiliatedAspspId", "accountContext") == ("SWEDSESS", "08999", "private")
    assert (payment, product) == ("pay-1", PRODUCT)

  async def test_cancels_at_the_bank_a_waiting_payment_whose_invoice_no_longer_needs_paying_and_signs_the_rest(self, world: SigningWorld) -> None:
    batch, (one, two) = await world.signing({}, {})
    await world.close_invoice(two)
    bank = world.signs()
    result = await world.restart(batch)
    assert result.ok
    assert result.data["batch_id"] != str(batch)
    assert [args[1:] for args in bank.asked("cancel_payment")] == [("pay-2", PRODUCT)]
    assert await world.named(two, "released") == [{"reason": "INVOICE_CLOSED", "cancelled_payment_id": "pay-2"}]
    assert await world.statuses([one, two]) == ["awaiting_signature", "cancelled"]
    assert ways_signed(bank) == [(FIRST_PAYMENT, "qr", None)]

  async def test_refuses_a_signing_that_is_still_active_and_one_with_nothing_left_to_sign(self, world: SigningWorld) -> None:
    world.signs()
    active, _ = await world.signing({}, status="awaiting_signature")
    assert code_of(await world.restart(active)) == (False, "PAYMENT_SIGNING_NOT_ACTIVE")
    held, _ = await world.signing({"provider_payment_id": None, "outcome_unknown_at": minutes_ago(5)}, status="failed")
    assert code_of(await world.restart(held)) == (False, "PAYMENT_SIGNING_NOTHING_TO_SIGN")


class TestAfterTheBankLetTheBankIDExpire:
  async def signed_once(self, world: SigningWorld) -> tuple[UUID, UUID]:
    batch, (order,) = await world.signing({}, provider_authorisation_id="auth-old")
    return batch, order

  async def test_cancels_the_payment_claims_the_order_again_creates_a_new_payment_under_a_new_key_and_signs_it(self, world: SigningWorld) -> None:
    batch, order = await self.signed_once(world)
    end_to_end = (await world.row(order))["end_to_end_id"]
    bank = world.signs(
      start_signing=[FORMAT_ERROR, started("auth-2", "bankid.qr.new")],
      create_payment={"providerPaymentId": "pay-2", "product": PRODUCT, **RCVD},
    )
    result = await world.restart(batch)
    assert result.ok
    fresh = result.data["batch_id"]
    assert fresh != str(batch)
    assert (result.data["status"], result.data["challenge"]["qrData"]) == ("awaiting_signature", "bankid.qr.new")
    # The expired payment is cancelled at the bank, confirmed, and its order released before anything new.
    assert [args[1:] for args in bank.asked("cancel_payment")] == [("pay-1", PRODUCT)]
    assert await world.named(order, "released") == [{"reason": "SIGNING_EXPIRED", "cancelled_payment_id": "pay-1"}]
    called = [name for name, _ in bank.calls]
    assert called.index("cancel_payment") < called.index("create_payment")
    assert (await world.batch(batch))["status"] == "failed"
    # Claimed again, created again under the second key, signed on the new payment.
    [(_, instruction)] = bank.asked("create_payment")
    row = await world.row(order)
    assert picked(instruction, "endToEndId", "attempt") == (row["end_to_end_id"], 2)
    assert row["end_to_end_id"] != end_to_end
    assert ways_signed(bank)[-1] == ({"kind": "payment", "providerPaymentId": "pay-2", "product": PRODUCT}, "qr", None)
    # The recreated payments live in a new signing: it keeps the number they were created with.
    assert await world.kept(fresh) == (SIGNER_NUMBER, "203.0.113.10")
    assert await world.named(order, "recreated_after_expired_signing") == [
      {"previous_batch_id": str(batch), "previous_provider_payment_id": "pay-1", "provider_code": "FORMAT_ERROR"}
    ]
    assert (str(row["batch_id"]), row["provider_payment_id"]) == (fresh, "pay-2")

  async def test_holds_the_order_for_a_person_when_the_bank_does_not_confirm_the_cancel_and_recreates_nothing(self, world: SigningWorld) -> None:
    batch, order = await self.signed_once(world)
    bank = world.signs(start_signing=FORMAT_ERROR, cancel_payment=NEEDS_SIGNING)
    result = await world.restart(batch)
    assert code_of(result) == (False, "PAYMENT_PROVIDER_REFUSED")
    assert picked(result.details, "provider_code", "held_for_person", "recreated") == ("FORMAT_ERROR", [str(order)], False)
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("submitted", batch, "pay-1")
    assert [s["id"] for s in await world.signings()] == [batch]
    assert bank.asked("create_payment") == []
    [error] = await world.named(order, "error")
    assert picked(error, "code", "reason") == ("BANK_CANCEL_NOT_CONFIRMED", "SIGNING_EXPIRED")

  async def test_reads_a_422_format_error_as_the_banks_own_refusal(self, world: SigningWorld) -> None:
    """crm#1282. The TS case throws the error from another copy of the module; Python has one, so what is left is the bank's own code and
    status, never UNEXPECTED_ERROR, and the recreate tried: the payment is cancelled first."""
    batch, order = await self.signed_once(world)
    bank = world.signs(start_signing=bank_error("FORMAT_ERROR", 422, message="format"), cancel_payment=TOO_LATE)
    result = await world.restart(batch)
    assert not result.ok
    assert picked(result.details, "provider_code", "http_status", "held_for_person", "recreated") == ("FORMAT_ERROR", 422, [str(order)], False)
    assert [args[1:] for args in bank.asked("cancel_payment")] == [("pay-1", PRODUCT)]
    assert [line["code"] for line in world.logged("payment signing did not start")] == ["FORMAT_ERROR"]

  async def test_never_recreates_on_a_refusal_of_a_first_start_or_on_a_refusal_signing_can_never_fix(self, world: SigningWorld) -> None:
    # No earlier authorisation: a FORMAT_ERROR is the plain refusal it always was.
    never_signed, _ = await world.signing({})
    first = world.signs(start_signing=FORMAT_ERROR)
    result = await world.restart(never_signed)
    assert (code_of(result), result.details["provider_code"]) == ((False, "PAYMENT_PROVIDER_REFUSED"), "FORMAT_ERROR")
    assert first.asked("cancel_payment") == first.asked("create_payment") == []

    # Signed before, but the person lacks the rights: stopped for good, never made anew.
    batch, (order,) = await world.signing({"provider_payment_id": "pay-7"}, provider_authorisation_id="auth-old")
    rights = world.signs(start_signing=bank_error("PSU_RIGHTS_MISSING", 400))
    result = await world.restart(batch)
    assert (code_of(result), result.details["provider_code"]) == ((False, "PAYMENT_PROVIDER_REFUSED"), "PSU_RIGHTS_MISSING")
    assert len(rights.asked("cancel_payment")) == 1
    assert rights.asked("create_payment") == []
    assert picked(await world.row(order), "status", "batch_id") == ("approved", None)


class TestAnOrderThatMovesWhileBankIDStarts:
  """A signing the status sync set back to waiting long after its last BankID: Signera igen restarts it."""

  async def test_hands_out_no_bankid_when_an_order_of_the_signing_is_released_here_while_the_bank_starts_it(self, world: SigningWorld) -> None:
    # Avbryt may release a payment that the bank holds unsigned and refuses to cancel (is_releasable_unsigned).
    old = {"submitted_at": minutes_ago(120)}
    batch, (one, two) = await world.signing(old, old, provider_authorisation_id="auth-old", signing_started_at=minutes_ago(120), signing_method="qr")
    released, signing_at_cancel = [], []

    async def cancel(_party: Any, payment: str, _product: str) -> dict[str, Any]:
      if payment == "pay-2":
        return TOO_LATE
      signing_at_cancel.append(picked(await world.batch(batch), "status", "provider_authorisation_id"))
      return {"outcome": "cancelled", "providerStatus": "CANC"}

    async def start(*_: Any) -> dict[str, Any]:
      # The release commits while the bank is starting BankID over both payments.
      signer = {"ipAddress": None, "userAgent": None}
      released.append(await cancel_payment_order(world.ctx, {"orderId": str(two), "releaseUnsigned": True, "signer": signer}))
      return started("auth-new", "bankid.qr.new")

    world.signs(cancel_payment=cancel, start_signing=start)
    result = await world.restart(batch)
    # The race happened: the second order is cancelled here, its payment still unsigned at the bank.
    assert picked(released[0].data, "cancelled", "released_unsigned") == (True, True)
    assert picked(await world.row(two), "status", "provider_payment_id") == ("cancelled", "pay-2")
    # Nobody gets the BankID that would sign it, and nothing offers it later.
    assert code_of(result) == (False, "PAYMENT_SIGNING_NOT_ACTIVE")
    assert "bankid.qr.new" not in repr(result)
    # The signing ended before the first cancel at the bank, so no poll offered its BankID meanwhile; the rest of it then stops as any
    # signing that cannot go on: cancelled at the bank, back to approved.
    assert signing_at_cancel == [("failed", "auth-new")]
    assert picked(await world.batch(batch), "status", "provider_authorisation_id") == ("failed", "auth-new")
    assert picked(await world.row(one), "status", "provider_payment_id") == ("approved", None)
    assert ("error", {"code": "ORDER_MOVED_DURING_SIGNING_START", "stage": "start"}) in await world.signing_events(batch)

  @pytest.mark.parametrize("orders_readable", [True, False])
  async def test_ends_the_signing_before_anyone_gets_its_bankid_when_its_orders_cannot_be_moved_into_it(
    self, world: SigningWorld, orders_readable: bool
  ) -> None:
    """Two TS cases: the move into the signing answers with an error, and (orders_readable False) so does the read of the signing's orders
    after it: the orders read before the bank call are stopped."""
    batch, (order,) = await world.signing({"submitted_at": minutes_ago(120)}, provider_authorisation_id="auth-old", signing_started_at=minutes_ago(120))
    bank = world.signs(start_signing=started("auth-new", "bankid.qr.new"))
    if not orders_readable:
      world.cannot_read_signing(after=0)
    async with world.orders_cannot_enter_signing():
      with pytest.raises(DBAPIError, match="connection reset"):
        await world.restart(batch)
    assert picked(await world.batch(batch), "status", "provider_authorisation_id") == ("failed", "auth-new")
    assert [args[1:] for args in bank.asked("cancel_payment")] == [("pay-1", PRODUCT)]
    assert picked(await world.row(order), "status", "provider_payment_id") == ("approved", None)


class TestAMalformedSigningId:
  async def test_is_a_signing_that_does_not_exist(self, world: SigningWorld) -> None:
    """Not in the TS: Postgres refuses the uuid there, and the route answered it as not found."""
    world.signs()
    outcome = await order_signing.poll_payment_signing(world.ctx, {"batchId": "batch-1", "signer": SIGNER})
    assert code_of(outcome) == (False, "PAYMENT_ORDER_NOT_FOUND")
