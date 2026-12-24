"""Ports of src/lib/payments/orders/__tests__/signing.test.ts: the signing's poll (pollPaymentSigning) and the second signature at a bank
that takes it through the API (startSecondSignature). Real orders, signings and events; only the bank is a fake
(test_payments_order_signing_start has the start)."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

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
  SigningWorld,
  bank_error,
  code_of,
  picked,
  progress,
  qr,
  signing_world,
  started,
)
from api.transactions.payments import order_signing
from api.transactions.payments.order_signing import FOLLOW_BANK_CONFIRMATION, PERMANENT_SIGNING_FAILURES
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASKET = {"kind": "basket", "providerBasketId": "basket-old"}
IN_SIGNING = {"status": "awaiting_signature"}
FINALISED = progress("finalised")
ACSP = {"providerStatus": "ACSP", "status": "accepted", "messages": []}
ACTC = {"providerStatus": "ACTC", "status": "accepted", "messages": []}
PATC_API = {"providerStatus": "PATC", "status": "awaiting_second_signer", "messages": ["AUTHORISATION_PENDING_API"], "secondSignatureViaApi": True}
RECORDED = {"messages": ["AUTHORISATION_PENDING_API"], "second_signature_via_api": True}
"""The move to awaiting_second_signer as apply_provider_state records it when the adapter read the API from the bank."""
SECOND = {"personalNumber": "19850505-1238", "ipAddress": "203.0.113.20", "userAgent": "UA2"}
"""The other signatory, typed in the dialog."""


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
  return await signing_world(session, company, user, monkeypatch)


async def signing_of(world: SigningWorld, count: int = 2, **batch: Any) -> tuple[UUID, list[UUID]]:
  """A signing whose BankID is on the person's phone."""
  current = {"status": "awaiting_signature", "provider_authorisation_id": "auth-1", "signing_method": "qr", "signer_user_id": world.user}
  return await world.signing(*[IN_SIGNING] * count, **{**current, "signing_started_at": minutes_ago(1), **batch})


class TestPollPaymentSigning:
  async def test_returns_fresh_qr_data_to_the_person_signing(self, world: SigningWorld) -> None:
    batch, _ = await signing_of(world)
    bank = world.signs(poll_signing=progress("pending", challenge=qr("bankid.qr.2")))
    result = await world.poll(batch)
    assert result.ok
    assert result.data["challenge"]["qrData"] == "bankid.qr.2"
    assert bank.asked("poll_signing")[0][1:] == (BASKET, "auth-1", "qr")

    # With a kept PSU-ID the poll sends it, the person's IP and user agent along.
    await world.keep(batch)
    await world.poll(batch)
    party = bank.asked("poll_signing")[1][0]
    assert picked(party, "signerPersonalNumber", "psuIpAddress", "psuUserAgent") == (KEPT_PSU, "203.0.113.10", "UA")

  async def test_never_answers_a_signing_on_the_banks_own_page_with_a_link_less_challenge(self, world: SigningWorld) -> None:
    # crm#1282: the provider repeats the approach on every poll of a redirect signing, without the link the start minted.
    batch, _ = await signing_of(world, signing_method="redirect")
    bank = world.signs(poll_signing=progress("pending", challenge={**qr(None), "approach": "redirect"}))
    result = await world.poll(batch)
    assert picked(result.data, "status", "challenge", "failure_code") == ("awaiting_signature", None, None)
    assert bank.asked("poll_signing")[0][1:] == (BASKET, "auth-1", "redirect")

  async def test_gives_anyone_else_where_the_signing_stands_never_the_qr_and_does_not_drive_it(self, world: SigningWorld) -> None:
    batch, _ = await signing_of(world, signer_user_id=uuid4())
    bank = world.signs()
    result = await world.poll(batch)
    assert picked(result.data, "status", "challenge") == ("awaiting_signature", None)
    assert bank.calls == []

  @pytest.mark.parametrize(
    "code",
    [
      "PSU_RIGHTS_MISSING",
      "BANK_AGREEMENT_MISSING",
      "PSU_OPEN_BANKING_RIGHTS_MISSING",
      "PAYMENT_PRODUCT_AGREEMENT_MISSING",
      "KYC_INVALID",
      "BANKID_EXTENDED_USE_REQUIRED",
      "AMOUNT_LIMITATION_CONTROL_FAILED",
      "PSU_CREDENTIALS_INVALID",
    ],
  )
  async def test_ends_the_signing_for_good_when_the_fix_is_in_the_online_bank(self, world: SigningWorld, code: str) -> None:
    batch, orders = await signing_of(world)
    bank = world.signs(poll_signing=progress("failed", failure=code))
    result = await world.poll(batch)
    assert picked(result.data, "status", "failure_code", "sign_anew") == ("failed", code, [])
    assert [payment for _, payment, _ in bank.asked("cancel_payment")] == ["pay-1", "pay-2"]
    assert await world.statuses(orders) == ["approved", "approved"]
    assert (await world.batch(batch))["status"] == "failed"

  async def test_which_failures_are_permanent(self) -> None:
    """The TS compares with the browser's copy (components/payments/payment-order-status.ts), which the web chunk ports against this set."""
    assert {
      "PSU_RIGHTS_MISSING",
      "PSU_CREDENTIALS_INVALID",
      "PSU_OPEN_BANKING_RIGHTS_MISSING",
      "BANK_AGREEMENT_MISSING",
      "PAYMENT_PRODUCT_AGREEMENT_MISSING",
      "BANKID_NOT_ACTIVATED",
      "BANKID_EXTENDED_USE_REQUIRED",
      "KYC_INVALID",
      "TPP_KYC_INVALID",
      "AMOUNT_LIMITATION_CONTROL_FAILED",
      "SCA_REDIRECT_UNSUPPORTED",
    } == PERMANENT_SIGNING_FAILURES

  async def test_applies_each_payment_status_after_a_finalised_signing_a_second_signer_included(self, world: SigningWorld) -> None:
    batch, orders = await signing_of(world)
    world.signs(poll_signing=FINALISED, get_payment_state=[ACSP, PATC_API])
    assert (await world.poll(batch)).ok
    assert await world.statuses(orders) == ["accepted", "awaiting_second_signer"]
    assert (await world.batch(batch))["status"] == "awaiting_second_signer"


class TestABankIDThatEndsUnsigned:
  """crm#1470. The customer's case: one supplier payment, created at the bank, BankID on the same device backed out of, and the bank's answer
  SIGNING_SESSION_EXPIRED."""

  async def test_cancels_the_unsigned_payment_at_the_bank_and_sends_the_order_back_to_approved(self, world: SigningWorld) -> None:
    batch, (order,) = await signing_of(world, 1, signing_method="same_device")
    bank = world.signs(poll_signing=progress("failed", failure="SIGNING_SESSION_EXPIRED"))
    result = await world.poll(batch)
    assert [args[1:] for args in bank.asked("cancel_payment")] == [("pay-1", PRODUCT)]
    # Back to Att betala, out of the signing and without a payment at the bank: the month's counter counts orders that hold one.
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("approved", None, None)
    assert (await world.batch(batch))["status"] == "failed"
    assert await world.named(order, "released") == [{"reason": "SIGNING_SESSION_EXPIRED", "cancelled_payment_id": "pay-1"}]
    assert ("error", {"code": "SIGNING_SESSION_EXPIRED", "stage": "signing"}) in await world.signing_events(batch)
    # The screen gets the bank's code and the order to sign anew in a new signing.
    assert picked(result.data, "status", "failure_code", "orders", "sign_anew") == ("failed", "SIGNING_SESSION_EXPIRED", [], [str(order)])

  async def test_does_the_same_for_every_payment_of_a_basket(self, world: SigningWorld) -> None:
    batch, orders = await signing_of(world)
    bank = world.signs(poll_signing=progress("failed", failure="USER_CANCEL"))
    result = await world.poll(batch)
    assert len(bank.asked("cancel_payment")) == 2
    assert await world.statuses(orders) == ["approved", "approved"]
    assert result.data["sign_anew"] == [str(o) for o in orders]

  @pytest.mark.parametrize("meanwhile", [{"status": "failed"}, {"provider_authorisation_id": "auth-2"}])
  async def test_cancels_nothing_when_the_attempt_it_read_is_over(self, world: SigningWorld, meanwhile: dict[str, Any]) -> None:
    """Another poll ended the attempt first, or a restart gave the signing a newer one."""
    batch, orders = await signing_of(world)

    async def poll(*_: Any) -> dict[str, Any]:
      await world.change("payment_order_batches", batch, meanwhile)
      return progress("failed", failure="USER_CANCEL")

    bank = world.signs(poll_signing=poll)
    result = await world.poll(batch)
    assert picked(result.data, "failure_code", "sign_anew") == ("USER_CANCEL", [])
    assert bank.asked("cancel_payment") == []
    assert await world.statuses(orders) == ["awaiting_signature", "awaiting_signature"]

  async def test_keeps_an_order_whose_cancel_the_bank_does_not_confirm_submitted_in_the_signing_for_a_person(self, world: SigningWorld) -> None:
    batch, (order,) = await signing_of(world, 1)
    too_late = {"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True}
    world.signs(poll_signing=progress("failed", failure="USER_CANCEL"), cancel_payment=too_late)
    result = await world.poll(batch)
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("submitted", batch, "pay-1")
    assert [e["code"] for e in await world.named(order, "error")] == ["BANK_CANCEL_NOT_CONFIRMED"]
    # Still in the signing, and no new signing is offered over it.
    assert picked(result.data, "status", "sign_anew") == ("failed", [])
    assert [picked(o, "id", "status") for o in result.data["orders"]] == [(str(order), "submitted")]

  async def test_never_cancels_a_payment_that_moved_on_while_the_bank_answered(self, world: SigningWorld) -> None:
    batch, (one, two) = await signing_of(world)

    async def poll(*_: Any) -> dict[str, Any]:
      # Meanwhile the first left this signing for another payment, and the second was signed in another session.
      await world.change("payment_orders", one, {"provider_payment_id": "pay-elsewhere"})
      await world.change("payment_orders", two, {"status": "accepted"})
      return progress("failed", failure="USER_CANCEL")

    bank = world.signs(poll_signing=poll)
    result = await world.poll(batch)
    assert bank.asked("cancel_payment") == []
    assert await world.statuses([one, two]) == ["awaiting_signature", "accepted"]
    assert result.data["sign_anew"] == []


class TestAPaymentTheBankConfirmsAfterTheRestOfTheSigning:
  """crm desk #1267."""

  async def signed(self, world: SigningWorld, signed_at: datetime, **batch: Any) -> tuple[UUID, UUID]:
    """A finished signing of two: the first accepted, the second still RCVD at the bank. The signing and the second order."""
    batch_id, (_, late) = await world.signing(
      {"status": "accepted", "provider_status": "ACSP"},
      IN_SIGNING,
      **{"status": "signed", "provider_authorisation_id": "auth-1", "signing_method": "qr", "signer_user_id": world.user, "signed_at": signed_at, **batch},
    )
    return batch_id, late

  async def test_reports_a_payment_still_rcvd_after_a_finalised_bankid_as_the_bank_confirming_it(self, world: SigningWorld) -> None:
    batch, (one, two) = await signing_of(world)
    world.signs(poll_signing=FINALISED, get_payment_state=[ACSP, RCVD])
    result = await world.poll(batch)
    assert picked(result.data, "status", "follow_up") == ("signed", True)
    assert [picked(o, "id", "status", "bank_confirming") for o in result.data["orders"]] == [
      (str(one), "accepted", False),
      (str(two), "awaiting_signature", True),
    ]
    # RCVD moved nothing.
    assert picked(await world.row(two), "status", "provider_status") == ("awaiting_signature", "RCVD")

  async def test_reads_that_payment_again_on_the_next_poll_and_stops_following_once_the_bank_accepted_it(self, world: SigningWorld) -> None:
    batch, late = await self.signed(world, minutes_ago(0.5))
    bank = world.signs(get_payment_state=ACSP)
    result = await world.poll(batch)
    # The BankID is over: only the late payment is read, the signing is not polled.
    assert [name for name, _ in bank.calls] == ["get_payment_state"]
    assert bank.asked("get_payment_state")[0][1:] == ("pay-2", PRODUCT)
    assert picked(await world.row(late), "status", "provider_status") == ("accepted", "ACSP")
    assert result.data["follow_up"] is False
    assert not any(o["bank_confirming"] for o in result.data["orders"])

  async def test_stops_following_when_the_bank_executed_it(self, world: SigningWorld) -> None:
    batch, late = await self.signed(world, minutes_ago(1))
    world.signs(get_payment_state={"providerStatus": "ACSC", "status": "executed", "messages": []})
    result = await world.poll(batch)
    assert (await world.row(late))["status"] == "executed"
    assert result.data["follow_up"] is False

  async def test_keeps_following_while_the_bank_still_answers_rcvd_never_moving_the_order_back(self, world: SigningWorld) -> None:
    batch, late = await self.signed(world, minutes_ago(1.5))
    world.signs()
    before = await world.events(late)
    result = await world.poll(batch)
    assert result.data["follow_up"] is True
    assert picked(result.data["orders"][1], "status", "bank_confirming") == ("awaiting_signature", True)
    assert await world.events(late) == before

  async def test_hands_the_payment_to_the_status_sync_once_the_follow_up_window_is_over(self, world: SigningWorld) -> None:
    batch, _ = await self.signed(world, minutes_ago((FOLLOW_BANK_CONFIRMATION + timedelta(seconds=1)).total_seconds() / 60))
    bank = world.signs()
    result = await world.poll(batch)
    assert bank.calls == []
    assert result.data["follow_up"] is False
    # Still signed and still confirming at the bank: never shown as waiting for a signature.
    assert picked(result.data["orders"][1], "status", "bank_confirming") == ("awaiting_signature", True)

  async def test_reads_nothing_for_anyone_but_the_person_who_signed(self, world: SigningWorld) -> None:
    batch, _ = await self.signed(world, minutes_ago(0.2), signer_user_id=uuid4())
    bank = world.signs()
    result = await world.poll(batch)
    assert bank.calls == []
    assert result.data["follow_up"] is False
    assert result.data["orders"][1]["bank_confirming"] is True


class TestTheSecondSignatureAtABankThatTakesItThroughTheApi:
  """SEB (Open Payments' answer, 2026-10-28): the first BankID of a basket finalises within seconds without a signature and leaves the
  payments PATC with AUTHORISATION_PENDING_API; the other signatory signs the same basket through a new authorisation under their own PSU-ID.
  Production, 20 Oct: a basket of two whose first BankID finalised in 1.98 s; nobody could give the second signature and SEB rejected the
  payments on the pay date."""

  async def waiting(self, world: SigningWorld, *, via_api: int = 2, detail: dict[str, Any] | None = None, **batch: Any) -> tuple[UUID, list[UUID]]:
    """A basket of two the bank holds for the other signatory, created with the first one's number; the bank said the API for the first
    `via_api` of them."""
    patc = {"status": "awaiting_second_signer", "provider_status": "PATC"}
    current = {"status": "awaiting_second_signer", "provider_authorisation_id": "auth-1", "signing_method": "qr", "signer_user_id": world.user}
    batch_id, orders = await world.signing(patc, patc, **{**current, "signing_started_at": minutes_ago(10), "signed_at": minutes_ago(9), **batch})
    await world.keep(batch_id)
    for order in orders[:via_api]:
      await world.second_signer_recorded(order, batch_id, RECORDED if detail is None else detail)
    return batch_id, orders

  async def opened(self, world: SigningWorld) -> tuple[UUID, list[UUID]]:
    """The second signature started after the first BankID finalised."""
    return await self.waiting(world, provider_authorisation_id="auth-2", signing_started_at=minutes_ago(1))

  async def second(self, world: SigningWorld, batch: UUID, signer: dict[str, Any] = SECOND) -> Any:
    return await order_signing.start_second_signature(world.ctx, {"batchId": str(batch), "method": "qr", "signer": signer})

  def nothing_undone(self, bank: Provider) -> bool:
    return not any(bank.asked(name) for name in ("create_payment", "create_signing_basket", "cancel_payment"))

  async def test_starts_a_new_authorisation_on_the_same_basket_under_the_other_signatorys_psu_id(self, world: SigningWorld) -> None:
    batch, orders = await self.waiting(world)
    before = await world.batch(batch)
    bank = world.signs(get_payment_state=PATC_API, start_signing=started("auth-2", "bankid.qr.second"))
    result = await self.second(world, batch)
    # The screen follows it as a signing in progress, with the other signatory's challenge.
    assert result.ok
    assert picked(result.data, "batch_id", "status") == (str(batch), "awaiting_signature")
    assert result.data["challenge"]["qrData"] == "bankid.qr.second"
    [(party, *way)] = bank.asked("start_signing")
    assert (*picked(party, "signerPersonalNumber", "psuIpAddress"), *way) == ("198505051238", "203.0.113.20", BASKET, "qr", None)
    # Each payment was read first, with the PSU-ID it was created with.
    assert [(p["signerPersonalNumber"], payment) for p, payment, _ in bank.asked("get_payment_state")] == [(KEPT_PSU, "pay-1"), (KEPT_PSU, "pay-2")]
    # The batch stays awaiting_second_signer and names this attempt.
    after = await world.batch(batch)
    assert picked(after, "status", "provider_authorisation_id", "signing_method", "signer_user_id") == (
      "awaiting_second_signer",
      "auth-2",
      "qr",
      world.user,
    )
    assert after["signing_started_at"] > before["signed_at"]
    assert ("signing_started", {"method": "qr", "second_signature": True}) in await world.signing_events(batch)
    # Nothing at the bank is made or undone, and the payments keep the first PSU-ID.
    assert self.nothing_undone(bank)
    assert await world.kept(batch) == (KEPT_PSU, None)
    assert await world.statuses(orders) == ["awaiting_second_signer", "awaiting_second_signer"]

  async def test_names_only_an_attempt_against_the_one_it_read(self, world: SigningWorld) -> None:
    """The TS asserts the condition on the replaced authorisation (`eq provider_authorisation_id auth-1`): a start that raced it wins."""
    batch, _ = await self.waiting(world)

    async def raced(*_: Any) -> dict[str, Any]:
      await world.change("payment_order_batches", batch, {"provider_authorisation_id": "auth-other"})
      return started("auth-2")

    world.signs(get_payment_state=PATC_API, start_signing=raced)
    assert code_of(await self.second(world, batch)) == (False, "PAYMENT_ORDERS_WRONG_STATUS")
    assert (await world.batch(batch))["provider_authorisation_id"] == "auth-other"

  async def test_refuses_the_number_the_first_signature_was_made_with(self, world: SigningWorld) -> None:
    batch, _ = await self.waiting(world)
    bank = world.signs()
    outcome = await self.second(world, batch, {**SECOND, "personalNumber": "19800101-9879"})
    assert code_of(outcome) == (False, "PAYMENT_SECOND_SIGNER_SAME_PERSON")
    assert bank.calls == []

  async def test_refuses_where_the_bank_takes_the_second_signature_in_its_online_bank(self, world: SigningWorld) -> None:
    batch, _ = await self.waiting(world, via_api=1)
    bank = world.signs()
    assert code_of(await self.second(world, batch)) == (False, "PAYMENT_SECOND_SIGNATURE_IN_ONLINE_BANK")
    assert bank.calls == []

  async def test_refuses_a_signing_that_does_not_wait_for_another_signatory(self, world: SigningWorld) -> None:
    batch, _ = await self.waiting(world, status="awaiting_signature")
    bank = world.signs()
    assert code_of(await self.second(world, batch)) == (False, "PAYMENT_SIGNING_NOT_ACTIVE")
    assert bank.calls == []

  async def test_leaves_the_payments_and_the_first_signature_where_they_were_when_the_bank_refuses_the_start(self, world: SigningWorld) -> None:
    batch, orders = await self.waiting(world)
    before = await world.batch(batch)
    bank = world.signs(get_payment_state=PATC_API, start_signing=bank_error("PSU_RIGHTS_MISSING", 403))
    result = await self.second(world, batch)
    assert (code_of(result), result.details["provider_code"]) == ((False, "PAYMENT_PROVIDER_REFUSED"), "PSU_RIGHTS_MISSING")
    # A permanent code stops a first signing; here the first signature stands and someone else may sign.
    assert self.nothing_undone(bank)
    assert await world.batch(batch) == before
    assert await world.statuses(orders) == ["awaiting_second_signer", "awaiting_second_signer"]

  async def test_ends_the_signing_without_a_bankid_when_the_payments_were_signed_in_the_online_bank_meanwhile(self, world: SigningWorld) -> None:
    batch, orders = await self.waiting(world)
    bank = world.signs(get_payment_state=ACTC)
    result = await self.second(world, batch)
    assert result.ok
    assert result.data["status"] == (await world.batch(batch))["status"] == "signed"
    assert await world.statuses(orders) == ["accepted", "accepted"]
    assert bank.asked("start_signing") == []

  async def test_polls_the_second_signature_with_the_other_signatorys_number(self, world: SigningWorld) -> None:
    batch, _ = await self.opened(world)
    bank = world.signs(poll_signing=progress("pending", challenge=qr("bankid.qr.3")))
    result = await world.poll(batch, signer=SECOND)
    assert result.data["status"] == "awaiting_signature"
    assert result.data["challenge"]["qrData"] == "bankid.qr.3"
    [(party, *asked)] = bank.asked("poll_signing")
    assert (party["signerPersonalNumber"], *asked) == ("198505051238", BASKET, "auth-2", "qr")

  async def test_reads_each_payment_once_the_second_signature_finalised_and_ends_the_signing_signed(self, world: SigningWorld) -> None:
    batch, orders = await self.opened(world)
    before = await world.batch(batch)
    bank = world.signs(poll_signing=FINALISED, get_payment_state=ACTC)
    result = await world.poll(batch, signer=SECOND)
    assert picked(result.data, "status", "second_signature_here") == ("signed", False)
    assert [(p["signerPersonalNumber"], payment) for p, payment, _ in bank.asked("get_payment_state")] == [(KEPT_PSU, "pay-1"), (KEPT_PSU, "pay-2")]
    assert await world.statuses(orders) == ["accepted", "accepted"]
    after = await world.batch(batch)
    assert after["status"] == "signed"
    assert after["signed_at"] > before["signed_at"]

  async def test_leaves_the_first_signature_when_the_second_bankid_is_cancelled_and_ends_only_that_attempt(self, world: SigningWorld) -> None:
    batch, orders = await self.opened(world)
    bank = world.signs(poll_signing=progress("failed", failure="USER_CANCEL"))
    result = await world.poll(batch, signer=SECOND)
    assert picked(result.data, "status", "failure_code", "second_signature_here") == ("awaiting_second_signer", "USER_CANCEL", True)
    # No BankID runs any more: the attempt is closed, its batch still waits for the other signatory.
    assert picked(await world.batch(batch), "status", "signing_started_at") == ("awaiting_second_signer", None)
    assert await world.statuses(orders) == ["awaiting_second_signer", "awaiting_second_signer"]
    assert self.nothing_undone(bank)
    ended = [("error", {"code": "USER_CANCEL", "stage": "second_signature"})]
    assert await world.signing_events(batch) == ended

    # A later poll of the closed attempt asks the bank nothing and logs nothing.
    later = await world.poll(batch, signer=SECOND)
    assert picked(later.data, "status", "failure_code") == ("awaiting_second_signer", None)
    assert len(bank.asked("poll_signing")) == 1
    assert await world.signing_events(batch) == ended

  async def test_says_after_the_first_bankid_that_the_other_signatory_signs_here_from_the_banks_message(self, world: SigningWorld) -> None:
    batch, orders = await signing_of(world)
    world.signs(poll_signing=FINALISED, get_payment_state=PATC_API)
    result = await world.poll(batch)
    assert picked(result.data, "status", "second_signature_here") == ("awaiting_second_signer", True)
    # The move to awaiting_second_signer keeps the bank's message: the record the signal is read from.
    assert [await world.named(o, "status_changed") for o in orders] == [[RECORDED], [RECORDED]]

  async def test_names_the_online_bank_when_the_bank_did_not_say_the_api_and_asks_nothing(self, world: SigningWorld) -> None:
    batch, _ = await self.waiting(world, detail={"messages": ["SOMETHING_ELSE"]})
    bank = world.signs()
    result = await world.poll(batch, signer=SIGNER)
    assert picked(result.data, "status", "second_signature_here") == ("awaiting_second_signer", False)
    assert bank.calls == []
