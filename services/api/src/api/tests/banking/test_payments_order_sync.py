"""Port of src/lib/payments/orders/__tests__/sync.test.ts, the status sync itself (api.transactions.payments.order_sync): the claims
nobody finished, the signings nobody finished, the payments of closed invoices, the signer's IP address. What bounds a run is
test_payments_order_sync_bounds.py, the debit sweeps test_payments_order_debit_sweeps.py.

The rows, the RPCs and the lifecycle triggers are the migrated database's; the bank is a registered fake."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.payment_order_world import minutes_ago
from api.tests.banking.payment_provider_fake import Provider
from api.tests.banking.payment_signing_world import CANCELLED, KEPT_PSU, PRODUCT, TAX, bank_error, picked, progress
from api.tests.banking.payment_sync_world import ACSP, SyncWorld, down, no_banks, refused_read, sync_world
from api.transactions.payments import order_sync
from api.transactions.payments.order_skattekonto_underway import skattekonto_payments_covering
from api.transactions.payments.order_status import UNANSWERED_SIGNING_MINUTES
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IP = "203.0.113.10"
PAST, WITHIN = UNANSWERED_SIGNING_MINUTES + 5, UNANSWERED_SIGNING_MINUTES - 5


@pytest.fixture(autouse=True)
def _no_banks() -> Iterator[None]:
  yield from no_banks()


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SyncWorld:
  return await sync_world(session, company, user, monkeypatch)


class TestReadingAStatus:
  async def test_with_the_sparbank_and_the_account_context_the_paying_account_was_connected_with(self, world: SyncWorld) -> None:
    bank = world.signs()
    order = await world.at_bank("o1", "SWEDSESS", "08999")
    await world.pays_from(order, {"psu_type": "personal"})
    await world.sync()
    [(party, payment, product)] = bank.asked("get_payment_state")
    assert picked(party, "debtorBic", "affiliatedAspspId", "accountContext", "signerPersonalNumber") == ("SWEDSESS", "08999", "private", None)
    assert (payment, product) == ("pay-o1", PRODUCT)

  async def test_sends_the_kept_psu_id_and_ip_address_on_every_read_and_cancel_read_once_per_signing_with_no_user_agent(self, world: SyncWorld) -> None:
    bank = world.signs()
    kept, [closed, _] = await world.signing({}, {})
    await world.keep(kept, IP)
    await world.close_invoice(closed)
    other, _ = await world.signing({"provider_payment_id": "pay-3"})
    read: list[UUID] = []
    real = order_sync.stored_batch_signer

    async def signer(session: AsyncSession, batch_id: UUID) -> Any:
      read.append(batch_id)
      return await real(session, batch_id)

    world.monkeypatch.setattr(order_sync, "stored_batch_signer", signer)

    await world.sync()

    asked = {args[1]: picked(args[0], "signerPersonalNumber", "psuIpAddress", "psuUserAgent") for args in bank.asked("get_payment_state")}
    # A signing without a kept number or address reads as before: no PSU-ID, no IP, never a guessed one.
    assert asked == {"pay-1": (KEPT_PSU, IP, None), "pay-2": (KEPT_PSU, IP, None), "pay-3": (None, None, None)}
    [(party, payment, product)] = bank.asked("cancel_payment")
    assert (picked(party, "signerPersonalNumber", "psuIpAddress", "psuUserAgent"), payment, product) == ((KEPT_PSU, IP, None), "pay-1", PRODUCT)
    assert sorted(read) == sorted([kept, other])

  async def test_reads_an_abandoned_signings_payments_with_the_psu_id_and_the_ip_address_they_were_created_with(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=ACSP)
    batch, _ = await world.held()
    await world.keep(batch, "2001:db8::1")
    await world.sync()
    party, payment, _ = bank.asked("get_payment_state")[0]
    assert (picked(party, "signerPersonalNumber", "psuIpAddress"), payment) == ((KEPT_PSU, "2001:db8::1"), "pay-1")

  async def test_moves_payments_the_bank_holds_forward_executed_included(self, world: SyncWorld) -> None:
    world.signs(get_payment_state={"providerStatus": "ACSC", "status": "executed", "messages": []})
    order = await world.at_bank("o1", status="accepted")
    result = await world.sync()
    assert picked(result, "checked", "moved") == (1, 1)
    row = await world.row(order)
    assert picked(row, "status", "provider_status") == ("executed", "ACSC")
    assert row["executed_at"] is not None

  async def test_skips_companies_the_registered_provider_does_not_serve(self, world: SyncWorld) -> None:
    bank = world.signs()
    world.monkeypatch.setattr(Provider, "is_available_for", lambda *_: False)
    await world.at_bank("o1", status="accepted")
    result = await world.sync()
    assert picked(result, "checked", "moved", "errors") == (0, 0, 0)
    assert "noProvider" not in result
    assert bank.calls == []


class TestWithoutAProvider:
  async def test_sweeps_claims_nobody_finished_before_anything_else_and_never_a_create_still_running(self, world: SyncWorld) -> None:
    claimed = {"provider_payment_id": None, "provider_payment_product": None, "provider_status": None}
    _, [died, never_started, running] = await world.signing(
      {**claimed, "create_started_at": minutes_ago(20)}, {**claimed, "submitted_at": minutes_ago(20)}, {**claimed, "create_started_at": minutes_ago(14)}
    )
    result = await world.sync()
    assert picked(result, "markedUnknown", "released", "noProvider") == (1, 1, True)
    assert picked(await world.row(died), "status", "provider_error_code") == ("submitted", "CREATE_NOT_FINISHED")
    assert (await world.row(never_started))["status"] == "approved"
    assert picked(await world.row(running), "status", "outcome_unknown_at") == ("submitted", None)

  async def test_a_sweep_the_database_refuses_is_one_error_and_the_run_goes_on(self, world: SyncWorld) -> None:
    async with world.refusing("payment_orders", "true"):
      await world.signing({"provider_payment_id": None, "create_started_at": minutes_ago(20)})
      assert picked(await world.sync(), "markedUnknown", "errors") == (0, 1)
    assert world.errors("stale payment order claims could not be swept")[0]["error"] == "connection reset"

  async def test_stops_after_the_stale_claim_sweep_and_the_ip_sweep(self, world: SyncWorld) -> None:
    batch, [order] = await world.held()
    assert await world.sync() == {
      "checked": 0,
      "moved": 0,
      "markedUnknown": 0,
      "released": 0,
      "abandoned": 0,
      "signedLate": 0,
      "cancelledForClosedInvoice": 0,
      "heldForPerson": 0,
      "settledByDebit": 0,
      "linkedByDebit": 0,
      "forgottenIps": 0,
      "deferred": 0,
      "banksNotAnswering": 0,
      "errors": 0,
      "noProvider": True,
    }
    assert ((await world.batch(batch))["status"], await world.statuses([order])) == ("awaiting_signature", ["awaiting_signature"])


class TestASigningNobodyFinished:
  """The customer's case (crm#1470): BankID on the same device backed out of and the dialog closed, so no poll saw it end; the sync finds
  it 15 minutes on."""

  async def test_asks_the_bank_before_calling_it_abandoned_and_records_one_finished_after_the_dialog_closed(self, world: SyncWorld) -> None:
    world.signs(get_payment_state=ACSP)
    batch, orders = await world.held({}, {})
    result = await world.sync()
    assert picked(result, "signedLate", "abandoned", "moved") == (1, 0, 2)
    assert await world.statuses(orders) == ["accepted", "accepted"]
    signing = await world.batch(batch)
    assert signing["status"] == "signed"
    assert signing["signed_at"] is not None
    assert await world.signing_events(batch) == [("status_changed", {"source": "status_sync"})]

  async def test_leaves_one_started_less_than_15_minutes_ago_to_its_dialog(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=progress("failed", failure="USER_CANCEL"))
    batch, _ = await world.held(started=minutes_ago(14))
    await world.sync()
    assert bank.asked("poll_signing") == []
    assert (await world.batch(batch))["status"] == "awaiting_signature"

  async def test_asks_the_bankid_and_when_it_failed_cancels_the_payments_and_sends_the_orders_back_to_approved(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=progress("failed", failure="SIGNING_SESSION_EXPIRED"))
    batch, orders = await world.held({}, {})
    await world.keep(batch, IP)
    result = await world.sync()
    assert picked(result, "abandoned", "signedLate", "moved") == (1, 0, 0)
    [(party, *asked)] = bank.asked("poll_signing")
    assert asked == [{"kind": "basket", "providerBasketId": "basket-at-bank"}, "auth-1", "same_device"]
    cancels = bank.asked("cancel_payment")
    assert [args[1:] for args in cancels] == [("pay-1", PRODUCT), ("pay-2", PRODUCT)]
    assert {picked(p, "signerPersonalNumber", "psuIpAddress") for p in (party, *(args[0] for args in cancels))} == {(KEPT_PSU, IP)}
    # Att betala again, no payment at the bank: nothing reads as in payment or counts as sent.
    for order in orders:
      assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("approved", None, None)
      assert [detail["reason"] for detail in await world.named(order, "released")] == ["SIGNING_ABANDONED"]
    assert (await world.batch(batch))["status"] == "failed"
    assert ("error", {"code": "SIGNING_ABANDONED", "provider_code": "SIGNING_SESSION_EXPIRED"}) in await world.signing_events(batch)

  async def test_keeps_an_order_whose_cancel_the_bank_does_not_confirm_submitted_with_its_payment_for_a_person(self, world: SyncWorld) -> None:
    too_late = {"outcome": "too_late", "providerStatus": "RCVD", "unsigned": True}
    world.signs(poll_signing=progress("failed", failure="USER_CANCEL"), cancel_payment=too_late)
    batch, [order] = await world.held()
    assert (await world.sync())["abandoned"] == 1
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("submitted", batch, "pay-1")
    assert (await world.batch(batch))["status"] == "failed"
    assert [detail["code"] for detail in await world.named(order, "error")] == ["BANK_CANCEL_NOT_CONFIRMED"]

  async def test_never_cancels_one_whose_bankid_finalised_while_the_bank_still_answers_rcvd(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=progress("finalised"))
    batch, orders = await world.held({}, {})
    assert picked(await world.sync(), "signedLate", "abandoned") == (1, 0)
    assert bank.asked("cancel_payment") == []
    assert (await world.batch(batch))["status"] == "signed"
    assert await world.statuses(orders) == ["awaiting_signature", "awaiting_signature"]

  @pytest.mark.parametrize(("bank_id", "errors"), [(progress("pending"), 0), (down(), 1)], ids=["still_open", "unreadable"])
  async def test_cancels_nothing_on_a_guess_the_signing_is_left_for_the_next_run(self, world: SyncWorld, bank_id: Any, errors: int) -> None:
    bank = world.signs(poll_signing=bank_id)
    batch, orders = await world.held({}, {}, started=minutes_ago(WITHIN))
    assert picked(await world.sync(), "abandoned", "signedLate", "errors") == (0, 0, errors)
    assert bank.asked("cancel_payment") == []
    assert (await world.batch(batch))["status"] == "awaiting_signature"
    assert [picked(await world.row(o), "status", "provider_payment_id") for o in orders] == [("awaiting_signature", "pay-1"), ("awaiting_signature", "pay-2")]
    assert await world.signing_events(batch) == []

  @pytest.mark.parametrize(("bank_id", "state"), [(progress("pending"), "pending"), (down(), "unreadable")], ids=["still_open", "unreadable"])
  async def test_stops_asking_past_the_cutoff_the_orders_go_back_to_submitted_nothing_cancelled(self, world: SyncWorld, bank_id: Any, state: str) -> None:
    bank = world.signs(poll_signing=bank_id)
    batch, orders = await world.held({}, {}, started=minutes_ago(PAST))
    assert picked(await world.sync(), "abandoned", "signedLate") == (1, 0)
    assert bank.asked("cancel_payment") == []
    # Signera igen on the row, as every unfinished signing was before crm#1470.
    assert (await world.batch(batch))["status"] == "created"
    rows = [picked(await world.row(o), "status", "batch_id", "provider_payment_id") for o in orders]
    assert rows == [("submitted", batch, "pay-1"), ("submitted", batch, "pay-2")]
    assert await world.signing_events(batch) == [("error", {"code": "SIGNING_ABANDONED", "bank_id": state})]

  async def test_an_attempt_restarted_while_the_bank_was_asked_is_not_touched(self, world: SyncWorld) -> None:
    batch, orders = await world.held(started=minutes_ago(PAST))

    async def restarted(*_: Any) -> dict[str, Any]:
      await world.change("payment_order_batches", batch, {"provider_authorisation_id": "auth-2"})
      return progress("pending")

    world.signs(poll_signing=restarted)
    assert (await world.sync())["abandoned"] == 0
    assert picked(await world.batch(batch), "status", "provider_authorisation_id") == ("awaiting_signature", "auth-2")
    assert await world.statuses(orders) == ["awaiting_signature"]

  async def test_reports_a_signing_the_bank_closed_whose_own_status_could_not_be_written_and_closes_it_on_the_next_run(self, world: SyncWorld) -> None:
    world.signs(get_payment_state={"providerStatus": "RJCT", "status": "rejected", "messages": [], "refusalCode": None})
    batch, orders = await world.held()
    async with world.refusing("payment_order_batches", "NEW.status = 'rejected'"):
      result = await world.sync()
    assert result["errors"] == 1
    assert await world.statuses(orders) == ["rejected"]
    assert (await world.batch(batch))["status"] == "awaiting_signature"
    [line] = world.errors("a signing the bank closed could not be closed")
    assert picked(line, "batchId", "status", "error") == (str(batch), "rejected", "connection reset")
    await world.sync()
    assert (await world.batch(batch))["status"] == "rejected"

  async def test_is_left_alone_when_nobody_can_ask_the_bank(self, world: SyncWorld) -> None:
    bank = world.signs()
    await world.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": world.company})
    batch, _ = await world.held({}, {})
    assert picked(await world.sync(), "abandoned", "signedLate") == (0, 0)
    assert (await world.batch(batch))["status"] == "awaiting_signature"
    assert bank.calls == []

  async def test_is_left_alone_while_the_bank_cannot_be_asked(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=down())
    batch, _ = await world.held({}, {})
    # Its two payments are asked about once for the signing and once with every payment at the bank.
    assert picked(await world.sync(), "abandoned", "signedLate", "errors") == (0, 0, 4)
    assert bank.asked("poll_signing") == []
    assert (await world.batch(batch))["status"] == "awaiting_signature"


class TestOrdersThatCannotFollowTheirSigningBack:
  """The signing is reset first, then its orders: a failed second write left them awaiting_signature under a 'created' signing, which this
  pass never reads again and Signera igen refuses (crm#2085)."""

  MESSAGE = "orders of an abandoned signing could not go back to submitted"

  async def test_are_never_counted_as_abandoned_and_the_next_run_ends_the_signing(self, world: SyncWorld) -> None:
    bank = world.signs(poll_signing=progress("pending"))
    batch, orders = await world.held({}, {}, started=minutes_ago(PAST))
    async with world.refusing("payment_orders", "NEW.status = 'submitted'"):
      result = await world.sync()
    assert picked(result, "abandoned", "signedLate", "errors") == (0, 0, 1)
    [line] = world.errors(self.MESSAGE)
    assert picked(line, "batchId", "retried", "error") == (str(batch), True, "connection reset")
    # Back where the run found it, for this attempt only: the next run reads it again.
    assert picked(await world.batch(batch), "status", "provider_authorisation_id") == ("awaiting_signature", "auth-1")
    assert await world.statuses(orders) == ["awaiting_signature", "awaiting_signature"]
    assert await world.signing_events(batch) == []

    assert (await world.sync())["abandoned"] == 1
    assert (await world.batch(batch))["status"] == "created"
    assert [picked(await world.row(o), "status", "provider_payment_id") for o in orders] == [("submitted", "pay-1"), ("submitted", "pay-2")]
    assert bank.asked("cancel_payment") == []

  @pytest.mark.parametrize(
    "meanwhile", [{"status": "awaiting_signature", "provider_authorisation_id": "auth-2"}, {"status": "failed"}], ids=["restarted", "stopped"]
  )
  async def test_never_puts_back_a_signing_moved_meanwhile(self, world: SyncWorld, meanwhile: dict[str, Any]) -> None:
    world.signs(poll_signing=progress("pending"))
    batch, _ = await world.held(started=minutes_ago(PAST))
    world.after_reset(lambda signing: world.change("payment_order_batches", signing, meanwhile))
    async with world.refusing("payment_orders", "NEW.status = 'submitted'"):
      result = await world.sync()
    assert result["abandoned"] == 0
    expected = {"provider_authorisation_id": "auth-1", **meanwhile}
    assert picked(await world.batch(batch), *expected) == tuple(expected.values())
    assert [line["retried"] for line in world.errors(self.MESSAGE)] == [False]


class TestAPaymentWhoseStatusTheBankRefusesToGive:
  """Seen 2026-10-30 to 2026-11-06: a SEB signing started before the signer's IP address was kept. Every 15 minutes the read was refused
  ("FORMAT_ERROR: PSU-IP-Address is mandatory for payment"), the sweep left the signing for the next run, and it never ended."""

  async def test_the_bankid_is_asked_instead_and_past_the_cutoff_the_orders_go_back_to_submitted(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=refused_read(), poll_signing=refused_read())
    batch, [order] = await world.held(TAX, started=minutes_ago(8 * 24 * 60))
    assert picked(await world.sync(), "abandoned", "signedLate", "moved") == (1, 0, 0)
    assert len(bank.asked("poll_signing")) == 1
    assert bank.asked("cancel_payment") == []
    # Signera igen and Avbryt on the row: both ask the bank with the person present.
    assert (await world.batch(batch))["status"] == "created"
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("submitted", batch, "pay-1")
    detail = {"code": "SIGNING_ABANDONED", "bank_id": "unreadable", "payment_status": "refused"}
    assert await world.signing_events(batch) == [("error", detail)]

  async def test_records_the_signing_finished_when_the_bankid_says_it_finalised(self, world: SyncWorld) -> None:
    bank = world.signs(get_payment_state=refused_read(), poll_signing=progress("finalised"))
    batch, orders = await world.held(started=minutes_ago(PAST))
    assert picked(await world.sync(), "signedLate", "abandoned") == (1, 0)
    assert ((await world.batch(batch))["status"], await world.statuses(orders)) == ("signed", ["awaiting_signature"])
    assert bank.asked("cancel_payment") == []

  async def test_ends_a_signing_whose_bankid_failed_as_any_other_only_a_confirmed_cancel_lets_an_order_go(self, world: SyncWorld) -> None:
    failed = progress("failed", failure="SIGNING_SESSION_EXPIRED")
    bank = world.signs(get_payment_state=refused_read(), poll_signing=failed, cancel_payment=refused_read())
    batch, [order] = await world.held(started=minutes_ago(PAST))
    assert (await world.sync())["abandoned"] == 1
    assert len(bank.asked("cancel_payment")) == 1
    assert picked(await world.row(order), "status", "batch_id", "provider_payment_id") == ("submitted", batch, "pay-1")
    assert (await world.batch(batch))["status"] == "failed"

  async def test_leaves_one_whose_bankid_is_open_before_the_cutoff_and_never_takes_a_refused_read_for_a_closed_payment(self, world: SyncWorld) -> None:
    # The second payment reads cancelled, the first is refused: the signing is not "closed by the bank".
    async def state(_party: Any, payment_id: str, _product: str) -> dict[str, Any]:
      if payment_id == "pay-2":
        return {"providerStatus": "CANC", "status": "cancelled", "messages": []}
      raise refused_read()

    bank = world.signs(get_payment_state=state, poll_signing=progress("pending"))
    batch, orders = await world.held({}, {}, started=minutes_ago(WITHIN))
    assert picked(await world.sync(), "abandoned", "signedLate") == (0, 0)
    assert len(bank.asked("poll_signing")) == 1
    assert ((await world.batch(batch))["status"], await world.statuses(orders)) == ("awaiting_signature", ["awaiting_signature", "cancelled"])
    assert bank.asked("cancel_payment") == []

  @pytest.mark.parametrize(
    "failure",
    [
      bank_error("CONNECTOR_UNREACHABLE", retryable=True),
      bank_error("CONNECTOR_BANK_THROTTLED", 429, retryable=True),
      bank_error("CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN", 502, unknown=True),
      bank_error("CONNECTOR_PAYMENTS_PROVIDER_UNAVAILABLE", 503),
      bank_error("CONNECTOR_BUSY", 422, retryable=True),
    ],
    ids=["unreachable", "throttled", "answer_lost", "operator_must_act", "asked_to_retry"],
  )
  async def test_still_waits_when_the_read_failed_on_the_way(self, world: SyncWorld, failure: Exception) -> None:
    bank = world.signs(get_payment_state=failure, poll_signing=progress("pending"))
    batch, orders = await world.held(started=minutes_ago(PAST))
    assert picked(await world.sync(), "abandoned", "signedLate") == (0, 0)
    assert bank.asked("poll_signing") == []
    assert ((await world.batch(batch))["status"], await world.statuses(orders)) == ("awaiting_signature", ["awaiting_signature"])

  async def test_a_failed_read_never_moves_the_signing_start_so_the_payment_stops_counting_as_cover_at_the_cutoff(self, world: SyncWorld) -> None:
    """crm#1721; the TS moved the clock 45 minutes, here the signing starts 45 minutes earlier."""
    bank = world.signs(get_payment_state=bank_error("CONNECTOR_UNREACHABLE", retryable=True), poll_signing=progress("pending"))
    batch, [order] = await world.held({**TAX, "amount": 5000})

    async def cover_after(minutes: int) -> int:
      started = minutes_ago(minutes)
      await world.change("payment_order_batches", batch, {"signing_started_at": started})
      await world.sync()
      signing = await world.batch(batch)
      assert picked(signing, "status", "signing_started_at") == ("awaiting_signature", started)
      return int(skattekonto_payments_covering([{**await world.row(order), "signing": signing}], None, minutes_ago(0)))

    assert await cover_after(30) == 5000
    assert await cover_after(75) == 0
    assert bank.asked("get_payment_state") != []
    assert await world.statuses([order]) == ["awaiting_signature"]


class TestAClosedInvoice:
  async def test_cancels_at_the_bank_an_unsigned_payment_whose_invoice_was_paid_another_way_cancelling_its_order(self, world: SyncWorld) -> None:
    bank = world.signs()
    paid, open_ = await world.at_bank("o1"), await world.at_bank("o2")
    await world.close_invoice(paid)
    assert picked(await world.sync(), "cancelledForClosedInvoice", "heldForPerson") == (1, 0)
    [(party, payment, product)] = bank.asked("cancel_payment")
    assert (picked(party, "signerPersonalNumber", "accountContext", "affiliatedAspspId"), payment, product) == ((None, "corporate", None), "pay-o1", PRODUCT)
    assert await world.statuses([paid, open_]) == ["cancelled", "submitted"]
    assert await world.named(paid, "provider_cancelled") == [{"provider_payment_id": "pay-o1", "reason": "INVOICE_CLOSED"}]
    assert {event["actor_user_id"] for event in await world.events(paid) if event["event_type"] in ("provider_cancelled", "released", "cancelled")} == {None}

  async def test_leaves_an_unsigned_skattekonto_payment_waiting_beside_it(self, world: SyncWorld) -> None:
    bank = world.signs()
    paid, tax = await world.at_bank("o1"), await world.at_bank("t1", **TAX)
    await world.close_invoice(paid)
    assert (await world.sync())["cancelledForClosedInvoice"] == 1
    assert [args[1] for args in bank.asked("cancel_payment")] == ["pay-o1"]
    assert await world.statuses([paid, tax]) == ["cancelled", "submitted"]

  async def test_holds_for_a_person_a_payment_whose_cancel_the_bank_does_not_confirm_and_does_not_ask_again(self, world: SyncWorld) -> None:
    bank = world.signs(cancel_payment={"outcome": "not_cancelled", "providerStatus": "RCVD"})
    order = await world.at_bank("o1")
    await world.close_invoice(order)
    assert picked(await world.sync(), "cancelledForClosedInvoice", "heldForPerson") == (0, 1)
    [detail] = await world.named(order, "cancel_requested")
    assert picked(detail, "source", "provider_payment_id", "answer") == ("invoice_closed", "pay-o1", "not_cancelled")
    assert await world.statuses([order]) == ["submitted"]
    # The next run finds the attempt on record and leaves the order to a person.
    assert picked(await world.sync(), "cancelledForClosedInvoice", "heldForPerson") == (0, 0)
    assert len(bank.asked("cancel_payment")) == 1

  async def test_tries_a_cancel_that_never_reached_the_bank_again_on_the_next_run(self, world: SyncWorld) -> None:
    bank = world.signs(cancel_payment=[bank_error("RATE_LIMITED", 429, retryable=True), CANCELLED])
    order = await world.at_bank("o1")
    await world.close_invoice(order)
    assert picked(await world.sync(), "cancelledForClosedInvoice", "heldForPerson") == (0, 0)
    assert len(bank.asked("cancel_payment")) == 1
    assert await world.named(order, "cancel_requested") == []
    assert (await world.sync())["cancelledForClosedInvoice"] == 1


class TestTheSignersIpAddress:
  """Once the signing is closed. (The TS's case before the column exists has no counterpart: the schema is migrated first.)"""

  async def kept(self, world: SyncWorld, status: str) -> UUID:
    batch, _ = await world.signing({"status": status}, status="signed")
    await world.keep(batch, IP)
    return batch

  async def test_is_cleared_for_every_signing_none_of_whose_orders_is_at_the_bank_and_kept_while_one_still_is(self, world: SyncWorld) -> None:
    done, open_, moved = await self.kept(world, "executed"), await self.kept(world, "accepted"), await self.kept(world, "submitted")
    await world.session.execute(text("DELETE FROM payment_batch_psus WHERE batch_id = :b"), {"b": moved})
    empty = await world.session.scalar(
      text("""
        INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, status, order_count, total_amount, currency)
        VALUES (:c, :u, 'open_payments', 'payment', 'failed', 1, 1, 'SEK') RETURNING id
      """),
      {"c": world.company, "u": world.user},
    )
    await world.keep(empty, IP)
    # No payments provider either: the address is the signer's, not the bank's.
    assert picked(await world.sync(), "noProvider", "forgottenIps", "errors") == (True, 2, 0)
    assert [await world.kept(b) for b in (done, open_, empty)] == [(KEPT_PSU, None), (KEPT_PSU, IP), (KEPT_PSU, None)]

  async def test_is_cleared_after_a_run_that_asked_the_bank_too(self, world: SyncWorld) -> None:
    world.signs()
    done = await self.kept(world, "executed")
    assert picked(await world.sync(), "forgottenIps", "errors") == (1, 0)
    assert await world.kept(done) == (KEPT_PSU, None)

  @pytest.mark.parametrize("status", ["submitted", "awaiting_signature", "awaiting_second_signer", "accepted"])
  async def test_nothing_is_written_when_every_kept_signing_still_has_an_order_at_the_bank(self, world: SyncWorld, status: str) -> None:
    assert (await world.sync())["forgottenIps"] == 0
    batch = await self.kept(world, status)
    async with world.refusing("payment_batch_psus", "true"):
      assert picked(await world.sync(), "forgottenIps", "errors") == (0, 0)
    assert await world.kept(batch) == (KEPT_PSU, IP)

  async def test_a_failure_is_one_error_that_never_undoes_the_run(self, world: SyncWorld) -> None:
    done = await self.kept(world, "executed")
    async with world.refusing("payment_batch_psus", "true"):
      assert picked(await world.sync(), "forgottenIps", "errors") == (0, 1)
    assert len(world.errors("signer IP addresses of closed signings could not be cleared")) == 1
    assert await world.kept(done) == (KEPT_PSU, IP)
