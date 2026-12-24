"""Ports of src/lib/payments/orders/__tests__/signing.test.ts: starting a signing (startPaymentSigning), what a refused start answers, the
monthly cap, and sanitizedProviderMessage. The restart is test_payments_order_signing_restart, the poll and the second signature
test_payments_order_signing_poll.

The TS queued the database's answers; here the orders, signings, invoices, events and kept PSU-IDs are real rows and the two RPCs run, so a
case asserts what the rows became. Only the bank is a fake."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.payment_signing_world import (
  CANCELLED,
  CAPABLE,
  ORIGIN,
  PRODUCT,
  SIGNER,
  SIGNER_NUMBER,
  SPARBANK,
  TAX,
  SigningWorld,
  bank_error,
  code_of,
  created,
  picked,
  signing_world,
  started,
)
from api.transactions.payments import initiation_provider, order_signing
from api.transactions.payments.allowance import swedish_month_name
from api.transactions.payments.order_types import sanitized_provider_message
from api.transactions.payments.usage import current_usage_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FRIDAY, SUNDAY, MONDAY = date(2026, 10, 9), date(2026, 10, 11), date(2026, 10, 12)
IN_OUR_SCREEN = {**CAPABLE, "redirect": False}
ON_ITS_PAGE = {**CAPABLE, "decoupled": False}
BY_REDIRECT = {
  "providerAuthorisationId": "auth-1",
  "method": "redirect",
  "state": "pending",
  "challenge": {"approach": "redirect", "autostartToken": None, "qrData": None, "qrImage": None, "redirectUrl": "https://bank.example.se/sign/1"},
  "failureCode": None,
  "step": None,
}
TIMED_OUT = bank_error("CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", 502, unknown=True)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SigningWorld:
  return await signing_world(session, company, user, monkeypatch)


class TestStartPaymentSigning:
  async def test_writes_the_marker_before_each_create_stores_each_id_at_once_bundles_them_in_a_basket_and_starts_bankid(self, world: SigningWorld) -> None:
    one, two = await world.orders(2)
    seen: list[list[tuple[bool, str | None]]] = []

    async def create(*_: Any) -> dict[str, Any]:
      rows = [await world.row(o) for o in (one, two)]
      seen.append([(row["create_started_at"] is not None, row["provider_payment_id"]) for row in rows])
      return created(f"pay-{len(seen)}")

    async def start(*_: Any) -> dict[str, Any]:
      # Kept before BankID, so the status sync can read a payment still awaiting signature.
      [signing] = await world.signings()
      assert await world.kept(signing["id"]) == (SIGNER_NUMBER, "203.0.113.10")
      return started()

    bank = world.signs(create_payment=create, start_signing=start)
    result = await world.start([one, two])
    assert result.ok
    assert result.data["challenge"]["qrData"] == "bankid.qr.1"
    # Each create was preceded by its own marker, and the first id was stored before the second create.
    assert seen == [[(True, None), (False, None)], [(False, "pay-1"), (True, None)]]
    for order, payment in ((one, "pay-1"), (two, "pay-2")):
      row = await world.row(order)
      assert picked(row, "status", "provider_payment_id", "create_started_at", "outcome_unknown_at") == ("awaiting_signature", payment, None, None)
      assert (row["provider_payment_product"], str(row["batch_id"])) == (PRODUCT, result.data["batch_id"])
    # The basket is made for this signing: a later signing over the same payments makes its own (crm#1282).
    [(_, payments, signing_id)] = bank.asked("create_signing_basket")
    assert (payments, signing_id) == (["pay-1", "pay-2"], result.data["batch_id"])
    [(party, target, method, redirect)] = bank.asked("start_signing")
    assert (target, method, redirect) == ({"kind": "basket", "providerBasketId": "basket-at-bank"}, "qr", None)
    asked_as = picked(party, "signerPersonalNumber", "debtorBic", "companyOrgNumber", "accountContext", "affiliatedAspspId")
    assert asked_as == (SIGNER_NUMBER, "ESSESESS", "5566778899", "corporate", None)
    instruction = bank.asked("create_payment")[0][1]
    assert picked(instruction, "amount", "attempt", "requestedExecutionDate") == (Decimal("737.50"), 1, "2031-10-21")
    assert instruction["payee"] == {"type": "bankgiro", "bankgiro": "50501055", "name": "Derome Bygg AB"}
    assert instruction["reference"] == {"type": "ocr", "value": "4400112233"}
    signing = await world.batch(result.data["batch_id"])
    assert picked(signing, "status", "provider_batch_id", "provider_authorisation_id", "signing_method", "signer_user_id") == (
      "awaiting_signature",
      "basket-at-bank",
      "auth-1",
      "qr",
      world.user,
    )

  async def test_numbers_a_create_after_the_payments_the_bank_confirmed_cancelled_for_the_order(self, world: SigningWorld) -> None:
    one, two = await world.orders(2)
    for _ in range(2):
      await world.session.execute(
        text("INSERT INTO payment_order_events (company_id, payment_order_id, event_type) VALUES (:c, :o, 'provider_cancelled')"),
        {"c": world.company, "o": one},
      )
    bank = world.signs()
    assert (await world.start([one, two])).ok
    assert [instruction["attempt"] for _, instruction in bank.asked("create_payment")] == [3, 1]

  async def test_refuses_to_move_an_approved_skattekonto_order_onto_a_day_that_has_an_open_skattekonto_payment(self, world: SigningWorld) -> None:
    order = await world.order(**TAX, requested_execution_date=FRIDAY)
    held = await world.order(
      **TAX, requested_execution_date=MONDAY, status="accepted", provider="open_payments", provider_payment_id="pay-9", submitted_at=datetime.now(UTC)
    )
    bank = world.signs()
    before = await world.row(order)
    result = await world.start([order], today=SUNDAY.isoformat())
    assert code_of(result) == (False, "SKATTEKONTO_PAYMENT_DAY_TAKEN")
    assert result.details == {
      "payment_order_id": str(order),
      "requested_execution_date": "2026-10-12",
      "existing_payment_order_id": str(held),
      "existing_status": "accepted",
    }
    assert await world.row(order) == before
    assert bank.calls == []

  async def test_re_attests_an_approved_order_whose_day_is_no_banking_day_before_the_bank_is_asked(self, world: SigningWorld) -> None:
    weekend, ahead = await world.order(requested_execution_date=SUNDAY, approved_by=None), await world.order()
    bank = world.signs()
    assert (await world.start([weekend, ahead], today=SUNDAY.isoformat())).ok
    assert picked(await world.row(weekend), "requested_execution_date", "approved_by") == (MONDAY, world.user)
    assert await world.named(weekend, "unapproved") == [{"reason": "date_moved", "from": "2026-10-11", "to": "2026-10-12"}]
    assert await world.named(weekend, "approved") == [{"date_moved_from": "2026-10-11", "date_moved_to": "2026-10-12"}]
    assert await world.named(ahead, "unapproved") == []
    assert bank.asked("create_payment")[0][1]["requestedExecutionDate"] == "2026-10-12"

  async def test_sends_nothing_for_an_order_that_moved_before_its_create_could_be_marked(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs()
    real = order_signing._create_attempts

    async def swept(ctx: Any, orders: Any) -> Any:
      # The stale-claim sweep lets the order go between the claim and its create.
      await world.change("payment_orders", order, {"status": "approved", "batch_id": None})
      return await real(ctx, orders)

    world.monkeypatch.setattr(order_signing, "_create_attempts", swept)
    assert code_of(await world.start([order])) == (False, "PAYMENT_SIGNING_NOT_ACTIVE")
    assert bank.asked("create_payment") == []
    assert [s["status"] for s in await world.signings()] == ["failed"]

  async def test_checks_the_bank_and_the_company_verification_before_claiming_anything(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs(get_company_verification={"status": "invalid", "validUntil": None})
    assert code_of(await world.start([order])) == (False, "PAYMENT_COMPANY_VERIFICATION_REQUIRED")
    assert await world.signings() == []
    assert bank.asked("create_payment") == []
    # The provider's answer is stored, so the pages and the worklist know it without asking again.
    stored = await world.session.execute(text("SELECT status, valid_until FROM company_payment_verifications WHERE company_id = :c"), {"c": world.company})
    assert tuple(stored.one()) == ("invalid", None)

  async def test_signs_on_when_storing_the_verification_answer_fails(self, world: SigningWorld) -> None:
    order = await world.order()
    world.signs()
    async with hidden(world.session, "company_payment_verifications"):
      assert (await world.start([order])).ok
    [line] = world.logged("payments verification not stored at signing")
    assert "company_payment_verifications" in line["err"]

  async def test_asks_for_the_company_verification_in_the_corporate_context_only(self, world: SigningWorld) -> None:
    order = await world.order()
    await world.pays_from(order, SPARBANK)
    bank = world.signs(get_company_verification={"status": "invalid", "validUntil": None})
    assert (await world.start([order])).ok
    assert bank.asked("get_company_verification") == []
    [(party,)] = bank.asked("get_bank_capabilities")
    assert picked(party, "accountContext", "affiliatedAspspId", "debtorBic") == ("private", "08999", "SWEDSESS")

  @pytest.mark.parametrize(
    ("capabilities", "count", "code", "details"),
    [
      pytest.param({**ON_ITS_PAGE, "redirect": False}, 2, "PAYMENT_SIGNING_REDIRECT_UNSUPPORTED", None, id="signs-nowhere"),
      pytest.param(
        {**IN_OUR_SCREEN, "basket": {"supported": False, "maxPayments": None}}, 2, "PAYMENT_SIGNING_BASKET_UNSUPPORTED", {"max": 1}, id="no-baskets"
      ),
      pytest.param(
        {**IN_OUR_SCREEN, "basket": {"supported": True, "maxPayments": 2}}, 3, "PAYMENT_SIGNING_BASKET_TOO_LARGE", {"max": 2}, id="basket-too-large"
      ),
    ],
  )
  async def test_refuses_a_bank_that_cannot_sign_these_before_anything_is_created(
    self, world: SigningWorld, capabilities: dict[str, Any], count: int, code: str, details: Any
  ) -> None:
    orders = await world.orders(count)
    bank = world.signs(get_bank_capabilities=capabilities)
    result = await world.start(orders)
    assert (code_of(result), result.details) == ((False, code), details)
    assert await world.signings() == []
    assert bank.asked("create_payment") == []

  async def test_never_lets_the_senders_number_on_file_stand_in_on_the_payment_signing_link(self, world: SigningWorld) -> None:
    first, second = await world.orders(2)
    bank = world.signs()
    # The sender's own number is on file, from an earlier signing of theirs.
    assert (await world.start([first])).ok
    assert await world.signers_remembered() == 1
    refused = await world.start([second], signer={**SIGNER, "personalNumber": None, "lookupOnFile": False})
    assert code_of(refused) == (False, "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
    # A session looks the person's own number up.
    assert (await world.start([second], signer={**SIGNER, "personalNumber": None})).ok
    assert bank.asked("start_signing")[-1][0]["signerPersonalNumber"] == SIGNER_NUMBER

  async def test_on_a_definitive_refusal_mid_basket_cancels_the_payments_already_created_then_releases_them(self, world: SigningWorld) -> None:
    one, two, three = await world.orders(3)
    bank = world.signs(create_payment=[created("pay-1"), bank_error("FORMAT_ERROR", 400, message="Creditor account invalid")])
    result = await world.start([one, two, three])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_REFUSED")
    assert picked(result.details, "provider_code", "payment_order_id") == ("FORMAT_ERROR", str(two))
    assert len(bank.asked("create_payment")) == 2
    [(_, payment, product)] = bank.asked("cancel_payment")
    assert (payment, product) == ("pay-1", PRODUCT)
    assert bank.asked("create_signing_basket") == bank.asked("start_signing") == []
    # The confirmed cancel and the release go to the database together; the order never created is released, the refused one failed with its
    # answer.
    assert await world.statuses([one, two, three]) == ["approved", "failed", "approved"]
    assert await world.named(one, "provider_cancelled") == [{"provider_payment_id": "pay-1", "reason": "SIGNING_STOPPED"}]
    assert await world.named(one, "released") == [{"reason": "SIGNING_STOPPED", "cancelled_payment_id": "pay-1"}]
    assert await world.named(three, "released") == [{"reason": "SIGNING_STOPPED"}]
    refused = picked(await world.row(two), "create_started_at", "provider_error_code", "provider_error_message")
    assert refused == (None, "FORMAT_ERROR", "Creditor account invalid")
    assert [s["status"] for s in await world.signings()] == ["failed"]

  @pytest.mark.parametrize(
    ("cancel", "answer"),
    [
      ({"outcome": "needs_authorisation", "providerStatus": "RCVD"}, "needs_authorisation"),
      (bank_error("SERVICE_UNAVAILABLE", 503, retryable=True), "no_answer"),
    ],
  )
  async def test_keeps_an_order_with_its_payment_when_the_bank_does_not_confirm_the_cancel(self, world: SigningWorld, cancel: Any, answer: str) -> None:
    one, two = await world.orders(2)
    world.signs(create_payment=[created("pay-1"), bank_error("FORMAT_ERROR", 400)], cancel_payment=cancel)
    await world.start([one, two])
    assert picked(await world.row(one), "status", "provider_payment_id") == ("submitted", "pay-1")
    assert await world.named(one, "released") == []
    [error] = await world.named(one, "error")
    assert picked(error, "code", "answer") == ("BANK_CANCEL_NOT_CONFIRMED", answer)

  @pytest.mark.parametrize(("reference_type", "expected"), [("message", "OCR_REF_REQUIRED"), ("ocr", "OCR_REF_INVALID")])
  async def test_reports_a_payee_under_hard_ocr_control_by_what_the_payment_carried(self, world: SigningWorld, reference_type: str, expected: str) -> None:
    # Swedbank, 2026-10-26: a bankgiro under hard OCR control refused a payment referenced by invoice number.
    order = await world.order(reference_type=reference_type)
    world.signs(create_payment=bank_error("OCR_REF_INVALID", 422))
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_REFUSED")
    assert picked(result.details, "provider_code", "payment_order_id") == (expected, str(order))
    assert picked(await world.row(order), "status", "provider_error_code") == ("failed", expected)

  async def test_releases_never_fails_an_order_whose_create_failed_before_it_reached_the_bank(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs(create_payment=bank_error("RATE_LIMITED", 429, retryable=True))
    assert code_of(await world.start([order])) == (False, "PAYMENT_PROVIDER_UNAVAILABLE")
    # The bank's answer ends the create: the database lets the marker go only with it.
    assert await world.named(order, "released") == [{"reason": "CREATE_NOT_SENT", "code": "RATE_LIMITED"}]
    assert picked(await world.row(order), "status", "create_started_at", "provider_payment_id") == ("approved", None, None)
    assert len(bank.asked("create_payment")) == 1
    # No payment exists at the bank: no PSU-ID is kept.
    [signing] = await world.signings()
    assert await world.kept(signing["id"]) == (None, None)

  @pytest.mark.parametrize(
    ("error", "code"),
    [(bank_error("TIMEOUT", unknown=True), "TIMEOUT"), (TypeError("socket hang up"), "UNEXPECTED_ERROR")],
  )
  async def test_holds_the_order_as_outcome_unknown_and_never_fails_or_re_approves_it(self, world: SigningWorld, error: Exception, code: str) -> None:
    one, two = await world.orders(2)
    bank = world.signs(create_payment=[created("pay-1"), error])
    result = await world.start([one, two])
    assert code_of(result) == (False, "PAYMENT_ORDERS_OUTCOME_UNKNOWN")
    assert result.details["payment_order_id"] == str(two)
    held = await world.row(two)
    assert picked(held, "status", "provider_error_code", "create_started_at") == ("submitted", code, None)
    assert held["outcome_unknown_at"] is not None
    assert await world.named(two, "outcome_unknown") == [{"code": code, "source": "signing"}]
    # The payment that does exist is cancelled at the bank before its order is released; the held one is left alone.
    assert [payment for _, payment, _ in bank.asked("cancel_payment")] == ["pay-1"]
    assert (await world.row(one))["status"] == "approved"

  async def test_takes_an_id_whose_store_answer_was_lost_as_stored(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs()
    world.loses_the_payment_id(lands=True)
    assert (await world.start([order])).ok
    assert len(bank.asked("create_payment")) == 1
    assert bank.asked("cancel_payment") == []

  @pytest.mark.parametrize(
    ("cancel", "code"),
    [
      pytest.param(CANCELLED, "PAYMENT_PROVIDER_UNAVAILABLE", id="confirmed"),
      pytest.param({"outcome": "not_cancelled", "providerStatus": "RCVD"}, "PAYMENT_ORDERS_OUTCOME_UNKNOWN", id="not-confirmed"),
    ],
  )
  async def test_logs_the_bank_id_when_it_cannot_be_stored_and_cancels_the_orphan(self, world: SigningWorld, cancel: dict[str, Any], code: str) -> None:
    order = await world.order()
    bank = world.signs(cancel_payment=cancel)
    world.loses_the_payment_id(lands=False)
    assert code_of(await world.start([order])) == (False, code)
    [line] = world.logged("bank payment created but its id could not be stored")
    assert picked(line, "orderId", "providerPaymentId") == (str(order), "pay-1")
    [(_, payment, product)] = bank.asked("cancel_payment")
    assert (payment, product) == ("pay-1", PRODUCT)
    row = await world.row(order)
    if cancel is CANCELLED:
      assert await world.named(order, "provider_cancelled") == [{"provider_payment_id": "pay-1", "orphan": True}]
      assert await world.named(order, "released") == [{"reason": "PROVIDER_ID_NOT_STORED", "code": "PROVIDER_ID_NOT_STORED"}]
      assert row["status"] == "approved"
    else:
      assert await world.named(order, "released") == []
      assert picked(row, "status", "provider_error_code", "create_started_at") == ("submitted", "PROVIDER_ID_NOT_STORED", None)
      assert row["outcome_unknown_at"] is not None
    assert bank.asked("start_signing") == []

  async def test_cancels_the_payments_and_releases_the_orders_when_bankid_cannot_start_for_good(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs(start_signing=bank_error("PSU_RIGHTS_MISSING", 403))
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_REFUSED")
    assert result.details["provider_code"] == "PSU_RIGHTS_MISSING"
    assert [payment for _, payment, _ in bank.asked("cancel_payment")] == ["pay-1"]
    assert await world.named(order, "released") == [{"reason": "PSU_RIGHTS_MISSING", "cancelled_payment_id": "pay-1"}]
    assert [s["status"] for s in await world.signings()] == ["failed"]

  async def test_undoes_nothing_when_the_start_of_bankid_has_an_unknown_outcome(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs(start_signing=bank_error("TIMEOUT", unknown=True))
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_UNAVAILABLE")
    assert result.details["outcome_unknown"] is True
    assert bank.asked("cancel_payment") == []
    assert [s["status"] for s in await world.signings()] == ["created"]
    assert picked(await world.row(order), "status", "provider_payment_id") == ("submitted", "pay-1")

  async def test_never_starts_bankid_for_an_invoice_paid_another_way_since_the_claim(self, world: SigningWorld) -> None:
    order = await world.order()

    async def paid_meanwhile(*_: Any) -> dict[str, Any]:
      await world.close_invoice(order)
      return created("pay-1")

    bank = world.signs(create_payment=paid_meanwhile)
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_ORDERS_INELIGIBLE")
    assert result.details["orders"] == [str(order)]
    assert bank.asked("start_signing") == []

  async def test_signs_a_skattekonto_payment_in_one_basket_with_a_supplier_payment(self, world: SigningWorld) -> None:
    orders = [await world.order(), await world.order(**TAX)]
    bank = world.signs()
    assert (await world.start(orders)).ok
    assert len(bank.asked("start_signing")) == 1
    tax = bank.asked("create_payment")[1][1]
    assert tax["amount"] == Decimal("11000")
    assert tax["payee"] == {"type": "bankgiro", "bankgiro": "50501055", "name": "Skatteverket"}
    assert tax["reference"] == {"type": "ocr", "value": "1655446688087"}

  async def test_refuses_without_a_signer_personnummer_and_with_orders_that_are_not_approved(self, world: SigningWorld) -> None:
    approved, draft = await world.order(), await world.order(status="draft")
    world.signs()
    assert code_of(await world.start([approved], signer={**SIGNER, "personalNumber": None})) == (False, "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
    assert code_of(await world.start([draft])) == (False, "PAYMENT_ORDERS_WRONG_STATUS")

  async def test_maps_the_claim_refusals_to_their_own_codes(self, world: SigningWorld) -> None:
    order = await world.order()
    world.signs()
    refusals = [("mixed_currency", None), ("ineligible", [{"id": str(order), "reason": "not_payable"}]), ("invalid_payload", None)]
    for (code, details), expected in zip(refusals, ["PAYMENT_ORDERS_MIXED_CURRENCY", "PAYMENT_ORDERS_INELIGIBLE", "VALIDATION_ERROR"], strict=True):

      async def refuse(*_: Any, code: str = code, details: Any = details) -> dict[str, Any]:
        return {"ok": False, "code": code, "details": details}

      world.monkeypatch.setattr(order_signing, "claim_payment_orders_for_signing", refuse)
      result = await world.start([order])
      assert (code_of(result), result.details) == ((False, expected), {"claim_code": code, "claim_details": details})

  async def test_is_unavailable_without_a_registered_provider(self, world: SigningWorld) -> None:
    async def none(_company_id: Any) -> None:
      return None

    world.monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", none)
    assert code_of(await world.start([await world.order()])) == (False, "PAYMENTS_UNAVAILABLE")


class TestABankThatSignsOnlyOnItsOwnPage:
  async def test_signs_by_redirect_whatever_was_asked_and_names_betalningar_as_the_way_back(self, world: SigningWorld) -> None:
    bank = world.signs(get_bank_capabilities=ON_ITS_PAGE, start_signing=BY_REDIRECT)
    result = await world.start([await world.order()], returnOrigin=ORIGIN)
    assert result.ok
    assert picked(result.data["challenge"], "approach", "redirectUrl") == ("redirect", "https://bank.example.se/sign/1")
    assert bank.asked("create_payment")[0][0]["redirectPreferred"] is True
    [(party, target, method, back)] = bank.asked("start_signing")
    assert party["redirectPreferred"] is True
    assert (target, method) == ({"kind": "payment", "providerPaymentId": "pay-1", "product": PRODUCT}, "redirect")
    batch_id = result.data["batch_id"]
    assert back == {"returnUrl": f"{ORIGIN}/payments?signing={batch_id}", "returnState": batch_id}
    assert (await world.batch(batch_id))["signing_method"] == "redirect"

  async def test_refuses_before_anything_is_claimed_when_no_origin_to_come_back_to_is_known(self, world: SigningWorld) -> None:
    bank = world.signs(get_bank_capabilities=ON_ITS_PAGE)
    result = await world.start([await world.order()])
    assert code_of(result) == (False, "VALIDATION_ERROR")
    assert result.details["field"] == "return_origin"
    assert await world.signings() == []
    assert bank.asked("create_payment") == []

  async def test_takes_qr_at_a_bank_that_signs_in_our_screen_when_its_page_was_asked_for_but_it_has_none(self, world: SigningWorld) -> None:
    bank = world.signs(get_bank_capabilities=IN_OUR_SCREEN)
    await world.start([await world.order()], method="redirect", returnOrigin=ORIGIN)
    assert "redirectPreferred" not in bank.asked("create_payment")[0][0]
    [(_, _, method, back)] = bank.asked("start_signing")
    assert (method, back) == ("qr", None)

  async def test_lets_a_person_choose_the_bank_page_at_a_bank_that_offers_both(self, world: SigningWorld) -> None:
    bank = world.signs(start_signing=BY_REDIRECT)
    result = await world.start([await world.order()], method="redirect", returnOrigin=ORIGIN)
    [(_, _, method, back)] = bank.asked("start_signing")
    batch_id = result.data["batch_id"]
    assert (method, back) == ("redirect", {"returnUrl": f"{ORIGIN}/payments?signing={batch_id}", "returnState": batch_id})
    # Only a bank that signs nowhere else is told to prefer its page.
    assert "redirectPreferred" not in bank.asked("create_payment")[0][0]

  async def test_comes_back_to_the_payment_signing_links_own_page_when_the_token_route_names_it(self, world: SigningWorld) -> None:
    bank = world.signs(start_signing=BY_REDIRECT)
    result = await world.start([await world.order()], method="redirect", returnOrigin=ORIGIN, returnPath="/betala/tok")
    batch_id = result.data["batch_id"]
    assert bank.asked("start_signing")[0][3] == {"returnUrl": f"{ORIGIN}/betala/tok?signing={batch_id}", "returnState": batch_id}

  async def test_on_the_payment_signing_link_signs_with_the_typed_number_only_and_never_remembers_it_for_the_sender(self, world: SigningWorld) -> None:
    bank = world.signs()
    result = await world.start([await world.order()], signer={**SIGNER, "lookupOnFile": False}, returnOrigin=ORIGIN)
    assert result.ok
    assert bank.asked("start_signing")[0][0]["signerPersonalNumber"] == SIGNER_NUMBER
    assert await world.signers_remembered() == 0
    # Not remembered for the sender, but kept for this signing: its payments were created with it.
    assert await world.kept(result.data["batch_id"]) == (SIGNER_NUMBER, "203.0.113.10")


class TestARefusedStartSaysWhereItLeftThePayments:
  """crm#1357."""

  async def test_carries_the_signing_when_the_banks_create_timed_out(self, world: SigningWorld) -> None:
    # Seen 2026-10-21: one payment signed from a phone; the bank did not answer the create within Connect's 20 s. The order is held, and the
    # same start could only be refused again.
    order = await world.order()
    bank = world.signs(create_payment=TIMED_OUT)
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_ORDERS_OUTCOME_UNKNOWN")
    assert result.details["payment_order_id"] == str(order)
    signing = result.details["signing"]
    [batch] = await world.signings()
    assert picked(signing, "batch_id", "status", "challenge", "failure_code") == (
      str(batch["id"]),
      "failed",
      None,
      "CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN",
    )
    assert [picked(o, "id", "status", "outcome_unknown") for o in signing["orders"]] == [(str(order), "submitted", True)]
    assert bank.asked("start_signing") == []

  async def test_carries_the_signing_still_waiting_at_the_bank_when_bankid_did_not_start(self, world: SigningWorld) -> None:
    order = await world.order()
    bank = world.signs(start_signing=bank_error("CONNECTOR_PAYMENTS_PROVIDER_FAILED", 503, retryable=True))
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_UNAVAILABLE")
    assert result.details["provider_code"] == "CONNECTOR_PAYMENTS_PROVIDER_FAILED"
    signing = result.details["signing"]
    assert picked(signing, "status", "failure_code") == ("created", "CONNECTOR_PAYMENTS_PROVIDER_FAILED")
    assert [picked(o, "id", "status", "outcome_unknown") for o in signing["orders"]] == [(str(order), "submitted", False)]
    assert bank.asked("cancel_payment") == []

  async def test_carries_nothing_when_every_order_went_back_to_approved(self, world: SigningWorld) -> None:
    order = await world.order()
    world.signs(create_payment=bank_error("RATE_LIMITED", 429, retryable=True))
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_PROVIDER_UNAVAILABLE")
    assert "signing" not in result.details
    assert [r["reason"] for r in await world.named(order, "released")] == ["CREATE_NOT_SENT"]

  async def test_carries_nothing_when_the_signing_cannot_be_read_back(self, world: SigningWorld) -> None:
    order = await world.order()
    world.signs(create_payment=TIMED_OUT)
    world.cannot_read_signing(after=1)
    result = await world.start([order])
    assert code_of(result) == (False, "PAYMENT_ORDERS_OUTCOME_UNKNOWN")
    assert result.details["payment_order_id"] == str(order)
    assert "signing" not in result.details
    [batch] = await world.signings()
    assert [line["batchId"] for line in world.logged("refused signing could not be read back")] == [str(batch["id"])]


class TestTheMonthlyCapOnBankPayments:
  async def sent(self, world: SigningWorld, count: int) -> None:
    """Payments of this month outside the signing."""
    for n in range(count):
      await world.order(status="accepted", provider="open_payments", provider_payment_id=f"sent-{n}", submitted_at=datetime.now(UTC))

  @pytest.mark.parametrize("others", [pytest.param(5, id="under-the-cap"), pytest.param(8, id="exactly-on-the-cap")])
  async def test_starts_a_signing(self, world: SigningWorld, others: int) -> None:
    await self.sent(world, others)
    world.signs()
    assert (await world.start(await world.orders(2))).ok

  async def test_refuses_a_signing_over_the_cap_before_anything_moves_or_reaches_the_bank(self, world: SigningWorld) -> None:
    await self.sent(world, 9)
    orders = [await world.order(requested_execution_date=SUNDAY), await world.order()]
    before = [await world.row(o) for o in orders]
    bank = world.signs()
    result = await world.start(orders)
    period = current_usage_period()
    assert code_of(result) == (False, "BANK_PAYMENTS_ALLOWANCE_EXCEEDED")
    assert picked(result.details, "period", "used", "included", "cap", "billed", "unit_price_ore", "remaining", "requested") == (
      period,
      9,
      10,
      10,
      False,
      200,
      1,
      2,
    )
    assert result.message_sv is not None
    assert result.message_sv.startswith(f"Ni har använt 9 av 10 betalningar som ingår i {swedish_month_name(period)}.")
    assert "älj högst 1 betalning" in result.message_sv
    assert await world.signings() == []
    assert bank.calls == []
    # Not even the re-attest of a weekend date ran.
    assert [await world.row(o) for o in orders] == before

  async def test_follows_a_raised_allowance(self, world: SigningWorld) -> None:
    await world.session.execute(
      text("INSERT INTO company_bank_payment_allowances (company_id, monthly_payments) VALUES (:c, 40)"),
      {"c": world.company},
    )
    await self.sent(world, 30)
    world.signs()
    assert (await world.start(await world.orders(2))).ok

  @pytest.mark.parametrize("others", [pytest.param(3, id="under-the-cap"), pytest.param(8, id="exactly-on-the-cap")])
  async def test_signs_again_what_waits_at_the_bank_counting_the_waiting_payments_once(self, world: SigningWorld, others: int) -> None:
    await self.sent(world, others)
    batch, _ = await world.signing({}, {})
    world.signs()
    assert (await world.restart(batch)).ok

  async def test_refuses_to_sign_again_when_the_month_is_already_past_the_cap(self, world: SigningWorld) -> None:
    await self.sent(world, 9)
    batch, _ = await world.signing({}, {})
    bank = world.signs()
    result = await world.restart(batch)
    assert code_of(result) == (False, "BANK_PAYMENTS_ALLOWANCE_EXCEEDED")
    assert picked(result.details, "used", "included", "remaining", "requested") == (9, 10, 1, 2)
    assert bank.calls == []


class TestSanitizedProviderMessage:
  async def test_keeps_the_providers_words_short_with_account_numbers_and_personnummer_masked(self) -> None:
    error = bank_error("FORMAT_ERROR", message="Creditor account 5050-1055 invalid for 19900101-1239")
    assert sanitized_provider_message(error) == "Creditor account *** invalid for ***"
    assert sanitized_provider_message(bank_error("FORMAT_ERROR", message="x" * 500)) == "x" * 200

  async def test_keeps_no_text_from_anything_that_is_not_a_provider_failure(self) -> None:
    assert sanitized_provider_message(Exception('duplicate key value violates unique constraint "uq_payment_orders_end_to_end"')) is None
    assert sanitized_provider_message(TypeError("boom")) is None
