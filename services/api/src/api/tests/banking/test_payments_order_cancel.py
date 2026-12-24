"""Port of src/lib/payments/orders/__tests__/cancel-answer.test.ts (36): what a cancel does with each answer of the bank
(api.transactions.payments.order_lifecycle.cancel_payment_order), over real orders, the lifecycle trigger and a fake bank. A signing the
TS left out ("cannot be read") is a read the database refuses."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payment_order_world import PAYMENT_ID, PRODUCT, PaymentOrderWorld, minutes_ago
from api.tests.banking.payment_provider_fake import Provider, provider_error
from api.transactions.payments.initiation_provider import PaymentCancelResult, PaymentProviderError
from api.transactions.payments.order_lifecycle import RELEASE_UNSIGNED_AFTER_MINUTES, is_releasable_unsigned
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RCVD = {"providerStatus": "RCVD", "status": "submitted", "messages": []}
TOO_LATE_UNSIGNED: PaymentCancelResult = {"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True}
NOT_CONFIRMED: PaymentCancelResult = {"outcome": "not_cancelled", "providerStatus": None}
NEEDS_SIGNING: PaymentCancelResult = {"outcome": "needs_authorisation", "providerStatus": "ACTC"}
REFUSED = provider_error("refused", "PAYMENT_REFUSED", False, 400)
UNREADABLE = provider_error("format", "FORMAT_ERROR", False, 400)
CANCELLED_HERE = {"cancelled": True, "status": "cancelled"}
RELEASED = {**CANCELLED_HERE, "released_unsigned": True}


def signing(status: str, minutes: float | None = None, signed: bool = False) -> dict[str, Any]:
  return {
    "status": status,
    "signing_started_at": None if minutes is None else minutes_ago(minutes),
    "signed_at": minutes_ago((minutes or 0) - 1) if signed else None,
  }


OPEN, SIGNED = signing("awaiting_signature", 120), signing("signed", 120, signed=True)
"""A signing still open, and one whose BankID finished."""


def bank_state(provider_status: str, status: str) -> dict[str, Any]:
  return {"providerStatus": provider_status, "status": status, "messages": []}


class World(PaymentOrderWorld):
  provider: Provider

  async def ask(
    self, answer: Any, status: str = "submitted", signing: dict[str, Any] | None = None, *, state: Any = UNREADABLE, release: bool = False, **order: Any
  ) -> tuple[OperationOutcome, UUID]:
    """cancelAnswered / cancelRefused: cancel a waiting order the bank answers so; no `signing` is one that cannot be read."""
    self.provider = self.bank(cancel_payment=answer, get_payment_state=state)
    order_id = await self.waiting(status, signing=signing, **order)
    self.before = await self.row(order_id)
    return await self.cancel(order_id, signing_readable=signing is not None, releaseUnsigned=release), order_id

  async def refusal(self, asked: tuple[OperationOutcome, UUID], code: str, **details: Any) -> None:
    """The refusal, and an order that stays where it was: nothing is cancelled on a refusal."""
    outcome, order = asked
    assert (outcome.ok, outcome.code) == (False, code)
    assert {key: outcome.details.get(key) for key in details} == details
    assert await self.row(order) == self.before

  async def released(self, order: UUID, **extra: Any) -> None:
    """Cancelled here with the bank's word, its payment id kept, and the event says why."""
    row = await self.row(order)
    assert (row["status"], row["cancelled_by"], row["provider_status"], row["provider_payment_id"]) == ("cancelled", self.user, "RCVD", PAYMENT_ID)
    assert (await self.events(order))[-1] == {
      "event_type": "cancelled",
      "from_status": "submitted",
      "to_status": "cancelled",
      "provider_status": "RCVD",
      "actor_user_id": self.user,
      "detail": {"provider_payment_id": PAYMENT_ID, "reason": "UNSIGNED_AT_BANK_NOT_CANCELLABLE", "released_unsigned": True, **extra},
    }

  def reads(self) -> list[tuple[Any, ...]]:
    return [args[1:] for args in self.provider.asked("get_payment_state")]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await session.execute(text("UPDATE companies SET org_number = '556677-8899' WHERE id = :c"), {"c": company})
  return World(session, company, user, await insert_cash_account(session, company), monkeypatch)


@pytest.mark.asyncio
class TestACancelTheBankRefusesAsTooLate:
  async def test_says_the_payment_is_unsigned_not_executed_when_the_bank_refused_it_during_an_open_signing(self, world: World) -> None:
    asked = await world.ask(TOO_LATE_UNSIGNED, "awaiting_signature", signing("awaiting_signature"))
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", payment_order_id=str(asked[1]), provider_status="RCVD")

  async def test_says_the_same_for_a_payment_whose_signing_was_abandoned_and_that_waits_unsigned(self, world: World) -> None:
    await world.refusal(await world.ask(TOO_LATE_UNSIGNED), "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=False)

  async def test_keeps_too_late_for_a_payment_whose_bankid_finished_while_the_bank_still_answers_rcvd(self, world: World) -> None:
    await world.refusal(await world.ask(TOO_LATE_UNSIGNED, "awaiting_signature", signing("signed")), "PAYMENT_CANCEL_TOO_LATE")

  async def test_keeps_too_late_when_the_signing_of_an_order_awaiting_signature_cannot_be_read(self, world: World) -> None:
    await world.refusal(await world.ask(TOO_LATE_UNSIGNED, "awaiting_signature"), "PAYMENT_CANCEL_TOO_LATE")

  @pytest.mark.parametrize(
    ("status", "answer"),
    [
      pytest.param("accepted", {"outcome": "too_late", "providerStatus": "ACSC", "unsigned": False}, id="executed at the bank"),
      pytest.param("accepted", TOO_LATE_UNSIGNED, id="signed, still reported received"),
      pytest.param("submitted", {"outcome": "too_late", "providerStatus": None}, id="unsigned, no status given"),
    ],
  )
  async def test_keeps_too_late_for(self, world: World, status: str, answer: Any) -> None:
    await world.refusal(await world.ask(answer, status), "PAYMENT_CANCEL_TOO_LATE")

  async def test_does_not_read_the_payment_again_the_unsigned_release_has_its_own_path(self, world: World) -> None:
    await world.ask(TOO_LATE_UNSIGNED)
    assert world.reads() == []


@pytest.mark.asyncio
class TestACancelTheBankDoesNotConfirm:
  """crm#1699: SEB did not confirm the cancel of an unsigned payment, answered "not cancelled" to three retries, and had cancelled it a
  minute later, which only the 15-minute status sync picked up."""

  @pytest.mark.parametrize("answer", [NOT_CONFIRMED, NEEDS_SIGNING], ids=["not cancelled", "wants the cancel signed"])
  async def test_but_its_status_read_shows_the_payment_cancelled_the_order_follows_the_bank_at_once(self, world: World, answer: Any) -> None:
    outcome, order = await world.ask(answer, "awaiting_signature", signing("awaiting_signature"), state=bank_state("CANC", "cancelled"))
    assert (outcome.ok, outcome.data) == (True, CANCELLED_HERE)
    assert world.reads() == [(PAYMENT_ID, PRODUCT)]
    row = await world.row(order)
    assert (row["status"], row["provider_status"]) == ("cancelled", "CANC")
    # Who asked is on the event.
    assert (await world.events(order))[-1] == {
      "event_type": "status_changed",
      "from_status": "awaiting_signature",
      "to_status": "cancelled",
      "provider_status": "CANC",
      "actor_user_id": world.user,
      "detail": {},
    }

  async def test_a_payment_the_bank_rejected_closes_as_rejected_not_as_cancelled(self, world: World) -> None:
    outcome, order = await world.ask(NOT_CONFIRMED, state=bank_state("RJCT", "rejected"))
    assert (outcome.ok, outcome.data) == (True, {"cancelled": False, "status": "rejected"})
    row = await world.row(order)
    assert (row["status"], row["provider_status"]) == ("rejected", "RJCT")

  @pytest.mark.parametrize(("status", "sign"), [("submitted", None), ("awaiting_signature", signing("awaiting_signature"))])
  async def test_the_bank_still_reports_it_unsigned_says_it_is_not_paid_without_a_signature_and_changes_nothing(
    self, world: World, status: str, sign: Any
  ) -> None:
    asked = await world.ask(NOT_CONFIRMED, status, sign, state=RCVD)
    await world.refusal(asked, "PAYMENT_CANCEL_PENDING_UNSIGNED", payment_order_id=str(asked[1]), provider_status="RCVD")

  @pytest.mark.parametrize(
    ("status", "sign", "columns"),
    [
      pytest.param("awaiting_signature", signing("signed"), {}, id="its BankID finished while the bank still answers RCVD"),
      pytest.param("submitted", None, {"signed_at": minutes_ago(60)}, id="it carries a signature"),
      pytest.param("awaiting_signature", None, {}, id="its signing cannot be read"),
    ],
  )
  async def test_never_calls_a_payment_unsigned_when(self, world: World, status: str, sign: Any, columns: dict[str, Any]) -> None:
    await world.refusal(await world.ask(NOT_CONFIRMED, status, sign, state=RCVD, **columns), "PAYMENT_CANCEL_NOT_CONFIRMED")

  @pytest.mark.parametrize("state", [bank_state("ACSP", "accepted"), bank_state("ACSC", "executed"), UNREADABLE], ids=["accepted", "executed", "unreadable"])
  @pytest.mark.parametrize(("answer", "code"), [(NOT_CONFIRMED, "PAYMENT_CANCEL_NOT_CONFIRMED"), (NEEDS_SIGNING, "PAYMENT_CANCEL_NEEDS_SIGNING")])
  async def test_keeps_the_refusal_as_it_was_when_the_status_read_shows_the_payment(self, world: World, state: Any, answer: Any, code: str) -> None:
    # Only a payment the bank closed unpaid moves here; the rest is the status sync's.
    await world.refusal(await world.ask(answer, state=state), code)


@pytest.mark.asyncio
class TestAnUnsignedPaymentTheBankWillNotCancel:
  """crm#1282: Danske Bank takes neither a cancel nor a new signing of a started payment through its API, so an unsigned payment it holds
  stays RCVD for good, and the order with it, until a person releases it here."""

  async def test_says_the_order_may_be_released_once_its_signing_is_long_over_and_changes_nothing_yet(self, world: World) -> None:
    asked = await world.ask(TOO_LATE_UNSIGNED, signing=signing("failed", 60 * 24 * 10))
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", payment_order_id=str(asked[1]), releasable=True)

  async def test_releases_it_on_request_cancelled_here_with_the_banks_word_its_payment_id_kept_and_says_why(self, world: World) -> None:
    outcome, order = await world.ask(TOO_LATE_UNSIGNED, signing=signing("failed", 60 * 24 * 10), release=True)
    assert (outcome.ok, outcome.data) == (True, RELEASED)
    await world.released(order)

  async def test_asks_the_bank_again_first_and_cancels_as_usual_when_it_confirms_this_time(self, world: World) -> None:
    outcome, order = await world.ask({"outcome": "cancelled", "providerStatus": "CANC"}, signing=signing("failed", 120), release=True)
    assert (outcome.ok, outcome.data) == (True, CANCELLED_HERE)
    row = await world.row(order)
    assert (row["status"], row["provider_status"]) == ("cancelled", "CANC")

  @pytest.mark.parametrize(
    ("status", "answer", "sign"),
    [
      pytest.param("submitted", TOO_LATE_UNSIGNED, signing("failed", 5), id="a signing started minutes ago"),
      pytest.param("awaiting_signature", TOO_LATE_UNSIGNED, OPEN, id="a signing still open"),
      pytest.param("awaiting_signature", TOO_LATE_UNSIGNED, SIGNED, id="a signed payment still reported received"),
      pytest.param("accepted", TOO_LATE_UNSIGNED, signing("failed", 120), id="an accepted payment"),
      pytest.param(
        "submitted", {"outcome": "too_late", "providerStatus": "ACSC", "unsigned": False}, signing("failed", 120), id="a payment no longer reported unsigned"
      ),
      pytest.param("submitted", TOO_LATE_UNSIGNED, None, id="a signing that cannot be read"),
    ],
  )
  async def test_never_releases(self, world: World, status: str, answer: Any, sign: Any) -> None:
    asked = await world.ask(answer, status, sign, release=True)
    assert asked[0].code in ("PAYMENT_CANCEL_UNSIGNED_REFUSED", "PAYMENT_CANCEL_TOO_LATE")
    await world.refusal(asked, asked[0].code)


@pytest.mark.asyncio
class TestACancelTheBankRefusesWithAnError:
  """crm#1757: the bank refused the cancel of a payment nobody signed with an error instead of an answer (Connect's
  CONNECTOR_PAYMENTS_REFUSED). The order went straight to "the bank did not accept the payment", and the payment, RCVD at the bank, stayed
  for good."""

  async def test_reads_the_payment_and_one_the_bank_holds_unsigned_long_after_its_signing_is_the_unsigned_refusal(self, world: World) -> None:
    asked = await world.ask(REFUSED, signing=signing("created", 60 * 24 * 2), state=RCVD)
    details = {"payment_order_id": str(asked[1]), "provider_status": "RCVD", "releasable": True, "provider_code": "PAYMENT_REFUSED"}
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", **details)
    assert world.reads() == [(PAYMENT_ID, PRODUCT)]
    # The attempt is on the order's history.
    requested, error = await world.events(asked[1])
    assert (requested["event_type"], requested["actor_user_id"]) == ("cancel_requested", world.user)
    assert (error["event_type"], error["from_status"], error["actor_user_id"]) == ("error", "submitted", world.user)
    assert error["detail"] == {
      "code": "BANK_CANCEL_NOT_CONFIRMED",
      "answer": "refused",
      "provider_code": "PAYMENT_REFUSED",
      "provider_payment_id": PAYMENT_ID,
    }

  async def test_releases_it_on_request_the_bank_asked_again_the_refusal_on_the_event(self, world: World) -> None:
    outcome, order = await world.ask(REFUSED, signing=signing("created", 60 * 24 * 2), state=RCVD, release=True)
    assert (outcome.ok, outcome.data) == (True, RELEASED)
    assert len(world.provider.asked("cancel_payment")) == 1
    await world.released(order, provider_code="PAYMENT_REFUSED")

  async def test_says_try_again_not_releasable_while_its_last_bankid_started_minutes_ago(self, world: World) -> None:
    asked = await world.ask(REFUSED, signing=signing("created", 5), state=RCVD, release=True)
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=False)

  async def test_says_the_same_for_an_order_whose_bankid_is_still_open_and_never_releases_it(self, world: World) -> None:
    asked = await world.ask(REFUSED, "awaiting_signature", OPEN, state=RCVD, release=True)
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=False)

  @pytest.mark.parametrize(
    ("status", "sign", "state", "columns"),
    [
      pytest.param("submitted", signing("created", 120), bank_state("ACSP", "accepted"), {}, id="the bank reports it signed"),
      pytest.param("accepted", None, bank_state("ACSC", "executed"), {}, id="the bank reports it executed"),
      pytest.param("awaiting_signature", SIGNED, RCVD, {}, id="its BankID finished here while the bank still answers RCVD"),
      pytest.param("submitted", signing("created", 120), RCVD, {"signed_at": minutes_ago(119)}, id="it carries a signature"),
      pytest.param("awaiting_signature", None, RCVD, {}, id="its signing cannot be read"),
      pytest.param("submitted", signing("created", 120), UNREADABLE, {}, id="its status cannot be read"),
    ],
  )
  async def test_keeps_the_order_and_points_to_the_online_bank_when(self, world: World, status: str, sign: Any, state: Any, columns: dict[str, Any]) -> None:
    asked = await world.ask(REFUSED, status, sign, state=state, release=True, **columns)
    await world.refusal(asked, "PAYMENT_CANCEL_NOT_CONFIRMED", payment_order_id=str(asked[1]), provider_code="PAYMENT_REFUSED")

  async def test_closes_the_order_on_the_banks_word_when_the_read_shows_the_payment_closed_unpaid(self, world: World) -> None:
    outcome, order = await world.ask(REFUSED, state=bank_state("CANC", "cancelled"))
    assert (outcome.ok, outcome.data) == (True, CANCELLED_HERE)
    row = await world.row(order)
    assert (row["status"], row["provider_status"]) == ("cancelled", "CANC")

  @pytest.mark.parametrize(
    "error",
    [REFUSED, provider_error("psu", "PSU_RIGHTS_MISSING", False, 403), RuntimeError("unexpected")],
    ids=["a refusal", "missing rights", "an unexpected error"],
  )
  async def test_never_answers_that_the_bank_did_not_accept_the_payment_on(self, world: World, error: Exception) -> None:
    await world.refusal(await world.ask(error, signing=signing("created", 120), state=RCVD), "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=True)

  @pytest.mark.parametrize(
    "error",
    [provider_error("down", "SERVICE_UNAVAILABLE", True, 503), PaymentProviderError("timeout", "CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", False, 504, True)],
    ids=["cannot be reached", "may have had the cancel"],
  )
  async def test_says_the_bank_is_not_answering_and_reads_nothing_when_it(self, world: World, error: Exception) -> None:
    await world.refusal(await world.ask(error, signing=signing("created", 120), state=RCVD, release=True), "PAYMENT_PROVIDER_UNAVAILABLE")
    assert world.reads() == []


@pytest.mark.asyncio
class TestAnUnsignedPaymentWhoseCancelTheBankWantsSigned:
  """A bank that wants the cancel of a payment nobody signed signed first answers needs_authorisation (Swedbank: ACTC with a link to
  authorise the cancel). That signing is not offered here, the online bank does not show the unsigned payment, and the bank cancels
  nothing by itself: the order was told to wait for the status sync and cancel again, for weeks, with no way out."""

  async def test_is_the_unsigned_refusal_releasable_once_its_last_bankid_is_long_over_and_changes_nothing_yet(self, world: World) -> None:
    asked = await world.ask(NEEDS_SIGNING, signing=signing("created", 60 * 24 * 4), state=RCVD)
    details = {"payment_order_id": str(asked[1]), "provider_status": "RCVD", "releasable": True, "answer": "needs_authorisation"}
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", **details)
    assert world.reads() == [(PAYMENT_ID, PRODUCT)]

  async def test_is_releasable_on_the_claim_time_alone_for_an_order_never_put_in_a_signing(self, world: World) -> None:
    await world.refusal(await world.ask(NEEDS_SIGNING, state=RCVD, in_signing=False), "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=True)

  async def test_releases_it_on_request_the_bank_asked_again_the_answer_on_the_event(self, world: World) -> None:
    outcome, order = await world.ask(NEEDS_SIGNING, signing=signing("created", 60 * 24 * 4), state=RCVD, release=True)
    assert (outcome.ok, outcome.data) == (True, RELEASED)
    assert len(world.provider.asked("cancel_payment")) == 1
    await world.released(order, answer="needs_authorisation")

  async def test_is_releasable_for_a_payment_the_bank_reports_pending_as_well(self, world: World) -> None:
    asked = await world.ask(NEEDS_SIGNING, signing=signing("created", 120), state=bank_state("PDNG", "submitted"))
    await world.refusal(asked, "PAYMENT_CANCEL_UNSIGNED_REFUSED", provider_status="PDNG", releasable=True)

  @pytest.mark.parametrize(
    ("status", "sign"),
    [
      pytest.param("submitted", signing("created", 5), id="its last BankID started minutes ago"),
      pytest.param("awaiting_signature", OPEN, id="its BankID is still open"),
      pytest.param("submitted", OPEN, id="its signing is open although the order says submitted"),
      pytest.param("submitted", None, id="its signing cannot be read"),
    ],
  )
  async def test_says_try_again_not_releasable_and_never_releases_when(self, world: World, status: str, sign: Any) -> None:
    await world.refusal(await world.ask(NEEDS_SIGNING, status, sign, state=RCVD, release=True), "PAYMENT_CANCEL_UNSIGNED_REFUSED", releasable=False)

  @pytest.mark.parametrize(
    ("status", "sign", "columns"),
    [
      pytest.param("awaiting_signature", SIGNED, {}, id="its BankID finished here while the bank still answers RCVD"),
      pytest.param("submitted", signing("created", 120), {"signed_at": minutes_ago(119)}, id="it carries a signature"),
      pytest.param("awaiting_signature", None, {}, id="its signing cannot be read"),
      pytest.param("accepted", signing("created", 120), {}, id="it is accepted"),
      pytest.param("awaiting_second_signer", signing("awaiting_second_signer", 120, signed=True), {}, id="it waits for a second signer"),
    ],
  )
  async def test_keeps_the_banks_answer_and_never_releases_when(self, world: World, status: str, sign: Any, columns: dict[str, Any]) -> None:
    await world.refusal(await world.ask(NEEDS_SIGNING, status, sign, state=RCVD, release=True, **columns), "PAYMENT_CANCEL_NEEDS_SIGNING")

  async def test_leaves_not_cancelled_as_it_was_the_status_syncs_never_released(self, world: World) -> None:
    asked = await world.ask(NOT_CONFIRMED, signing=signing("created", 60 * 24 * 4), state=RCVD, release=True)
    await world.refusal(asked, "PAYMENT_CANCEL_PENDING_UNSIGNED")


NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def ago(minutes: float) -> datetime:
  return NOW - timedelta(minutes=minutes)


class TestIsReleasableUnsigned:
  def releasable(self, order: dict[str, Any] | None = None, sign: dict[str, Any] | None = None, answer: Any = TOO_LATE_UNSIGNED, unread: bool = False) -> bool:
    row = {
      "status": "submitted",
      "provider_payment_id": "pay-1",
      "outcome_unknown_at": None,
      "create_started_at": None,
      "signed_at": None,
      "executed_at": None,
      "submitted_at": ago(60 * 24),
      "batch_id": "batch-1",
      **(order or {}),
    }
    read = None if unread else {"status": "failed", "signing_started_at": ago(60 * 24), "signed_at": None, **(sign or {})}
    return is_releasable_unsigned(row, read, answer, NOW)

  def test_allows_an_unsigned_payment_whose_signing_ended_long_ago_in_an_abandoned_or_a_stopped_signing(self) -> None:
    assert self.releasable()
    assert self.releasable(sign={"status": "created"})
    assert self.releasable(answer={"outcome": "too_late", "providerStatus": "PDNG", "unsigned": True})

  def test_counts_from_the_last_bankid_start_a_restart_included(self) -> None:
    assert self.releasable(sign={"signing_started_at": ago(RELEASE_UNSIGNED_AFTER_MINUTES)})
    assert not self.releasable(sign={"signing_started_at": ago(RELEASE_UNSIGNED_AFTER_MINUTES - 1)})
    assert not self.releasable({"submitted_at": ago(5)})

  @pytest.mark.parametrize(
    "order",
    [
      {"status": "awaiting_signature"},
      {"status": "accepted"},
      {"status": "executed"},
      {"signed_at": ago(60)},
      {"provider_payment_id": None},
      {"outcome_unknown_at": ago(60)},
    ],
    ids=["awaiting a signature", "accepted", "executed", "signed", "without a payment id", "with a create in doubt"],
  )
  def test_refuses_an_order(self, order: dict[str, Any]) -> None:
    assert not self.releasable(order)

  @pytest.mark.parametrize(
    "sign",
    [{"status": "awaiting_signature"}, {"status": "signed"}, {"status": "awaiting_second_signer"}, {"signed_at": ago(60)}, None],
    ids=["open", "signed", "waiting for a second signer", "with a signature on it", "unread"],
  )
  def test_refuses_an_order_whose_signing_is(self, sign: dict[str, Any] | None) -> None:
    assert not self.releasable(sign=sign, unread=sign is None)

  @pytest.mark.parametrize(
    "answer",
    [
      {"outcome": "too_late", "providerStatus": "ACSC", "unsigned": False},
      {"outcome": "not_cancelled", "providerStatus": "RCVD", "unsigned": True},
      {"outcome": "needs_authorisation", "providerStatus": "RCVD", "unsigned": True},
      {"outcome": "too_late", "providerStatus": None},
    ],
  )
  def test_refuses_any_other_bank_answer(self, answer: Any) -> None:
    assert not self.releasable(answer=answer)

  def test_allows_an_order_without_a_signing_on_its_claim_time_alone(self) -> None:
    assert self.releasable({"batch_id": None}, unread=True)
    assert not self.releasable({"batch_id": None, "submitted_at": ago(5)}, unread=True)
