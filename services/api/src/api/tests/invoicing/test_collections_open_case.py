"""Port of src/lib/collections/__tests__/open-case.test.ts, and what the handover leaves behind when it stops half way and the PDF it
sends, over the real database, storage and fake provider."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.events.bus import event_bus
from api.invoices import collections_open_case
from api.invoices.collections_case import case_view
from api.invoices.collections_case_actions import hand_over_invoice
from api.invoices.collections_case_document import HandoverDocumentError, read_archived_document
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_open_case import open_collection_case, prior_payments_for, retry_submitted_case, submission_stays_open
from api.invoices.collections_port import Answer, CollectionsCallContext, Input
from api.invoices.collections_rows import read_rows
from api.models.user import User
from api.tests.invoicing.collections_world import (
  ENV_OFF,
  OPENED_AT,
  TEST_DOCUMENT,
  CaseWorld,
  create_case_world,
  handover_document,
  refused_error,
  retryable_error,
)
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


async def hand_over(world: CaseWorld, deps: dict[str, Any] | None = None, **params: Any) -> dict[str, Any]:
  return await open_collection_case(world.deps(**(deps or {})), {"invoiceId": world.invoice, "expectedRemaining": 1250, **params})


async def cases(world: CaseWorld) -> list[dict[str, Any]]:
  return await read_rows(world.session, "SELECT * FROM collection_cases WHERE company_id = :c", c=world.company)


AGENT = {"channel": "agent"}


async def make_consumer(world: CaseWorld, personal_number: str | None) -> None:
  stored = encrypt_customer_personal_number(personal_number)
  await world.set("customers", world.customer, customer_type="individual", org_number=None, personal_number=stored)


def refused(outcome: dict[str, Any]) -> tuple[str, Any]:
  assert outcome["ok"] is False, outcome
  return outcome["code"], outcome.get("details")


def blocked_by(outcome: dict[str, Any]) -> list[str]:
  code, details = refused(outcome)
  assert code == "COLLECTION_NOT_ELIGIBLE"
  return [b["code"] for b in details["blocks"]]


def registered(outcome: dict[str, Any]) -> dict[str, Any]:
  assert (outcome["ok"], outcome.get("registered")) == (True, True), outcome
  return outcome["case"]  # type: ignore[no-any-return]


class TestOpenCollectionCase:
  @pytest.fixture(autouse=True)
  def _document(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)

  @pytest.fixture(autouse=True)
  def opened(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The payloads of the collection.case_opened events."""
    heard: list[Any] = []
    emit = event_bus.emit

    async def listen(event: Any, *, session: Any) -> None:
      if event.type == "collection.case_opened":
        heard.append(event.payload)
      await emit(event, session=session)

    monkeypatch.setattr(event_bus, "emit", listen)
    return heard

  async def test_reserves_the_case_sends_the_invoice_with_the_case_id_as_the_key_and_stores_the_provider_snapshot(
    self, world: CaseWorld, opened: list[Any]
  ) -> None:
    await world.set("invoices", world.invoice, your_reference="Anna Andersson")
    case = registered(await hand_over(world))
    [request] = world.adapter.sent("open_case")
    assert request["idempotencyKey"] == case["id"]
    invoice = request["invoice"]
    assert (invoice["ref"], invoice["number"], invoice["reference"]) == (world.invoice, "20261042", "Anna Andersson")
    assert (invoice["claimAmount"], invoice["claimVatAmount"], invoice["claimRemaining"]) == (1250, 250, 1250)
    assert (request["startStep"], request["reminderFeeAgreed"], request["lateInterest"]) == ("reminder", True, None)
    assert (request["priorPayments"], request["priorCredits"]) == ([], [])
    debtor = request["debtor"]
    assert (debtor["kind"], debtor["orgNumber"], debtor["personalNumber"]) == ("business", "5560125790", None)
    assert debtor["accountingDebtorRef"] == world.customer
    assert (request["document"]["filename"], request["document"]["sha256"]) == (TEST_DOCUMENT.filename, TEST_DOCUMENT.sha256)

    [row] = await cases(world)
    connection = await world.connection()
    assert (row["company_id"], row["connection_id"], row["origin"]) == (str(world.company), connection["id"], "handover")
    assert (row["submission_status"], row["submission_request"], row["stage"], row["is_open"]) == ("registered", None, "registered", True)
    assert (row["claim_amount"], row["opened_by"]) == (1250, str(world.user))
    assert row["provider_case_ref"].startswith("fake.")
    check = row["bank_check"]
    assert (check["outcome"], check["delivered_outcome"], check["attested_by"]) == ("pass", "delivered", None)
    [event] = opened
    assert (str(event.case_id), str(event.invoice_id), event.origin) == (row["id"], world.invoice, "handover")
    assert (str(event.company_id), str(event.user_id)) == (str(world.company), str(world.user))

  async def test_puts_the_handover_on_the_trail_newest_first_once_the_provider_registered_the_claim(self, world: CaseWorld) -> None:
    registered(await hand_over(world))
    [row] = await cases(world)
    older = {
      "id": "event-1",
      "occurred_at": "2026-08-31T00:00:00+00:00",
      "kind": "stage",
      "stage_from": None,
      "stage_to": "invoice_sent",
      "direction": "inbound",
      "label": "Fakturan är försenad",
      "amount": None,
      "provider_event_ref": "provider-1",
    }
    events = case_view(row, [older])["events"]
    assert [e["labelKey"] or e["label"] for e in events] == ["event_action_handover_reminder", "Fakturan är försenad"]
    assert (events[0]["occurredAt"], events[0]["amount"]) == (row["opened_at"], 1250)

  async def test_checks_everything_again_but_sends_nothing_on_a_dry_run(self, world: CaseWorld) -> None:
    outcome = await hand_over(world, AGENT, dryRun=True)
    assert (outcome["ok"], outcome["dryRun"]) == (True, True)
    preview = outcome["preview"]
    assert (preview["remaining_amount"], preview["bank_check"], preview["provider"]) == (1250, "pass", "Acme Inkasso")
    assert (world.adapter.sent("open_case"), await cases(world)) == ([], [])

  async def test_answers_the_start_gates_before_anything_else(self, world: CaseWorld) -> None:
    dark = await hand_over(world, {"env": ENV_OFF})
    assert (dark["code"], dark["status"]) == ("COLLECTIONS_DISABLED", 503)
    unpaid = await hand_over(world, {"facts": world.facts(capability=False)})
    assert (unpaid["code"], unpaid["status"]) == ("CAPABILITY_REQUIRED", 403)
    assert world.adapter.sent("open_case") == []

  async def test_refuses_when_what_is_still_owed_changed_since_the_dialog_opened(self, world: CaseWorld) -> None:
    await world.set("invoices", world.invoice, status="partially_paid", paid_amount=Decimal(250), remaining_amount=Decimal(1000))
    outcome = await hand_over(world)
    assert (refused(outcome), outcome["status"]) == (("COLLECTION_REMAINING_CHANGED", {"remaining": 1000}), 409)
    assert await cases(world) == []

  async def test_refuses_while_an_unbooked_bank_row_may_be_the_payment_until_a_person_dismisses_it(self, world: CaseWorld) -> None:
    row_id = await world.bank_row(day="2026-09-20", description="Betalning 20261042")
    assert refused(await hand_over(world)) == ("COLLECTION_BANK_CANDIDATES", {"candidates": [row_id]})
    registered(await hand_over(world, dismissedTransactionIds=[row_id]))
    [case] = await cases(world)
    [dismissed] = case["bank_check"]["dismissed"]
    assert (dismissed["transaction_id"], dismissed["by"]) == (row_id, str(world.user))

  async def test_takes_attestations_only_from_a_person_in_the_web_ui(self, world: CaseWorld) -> None:
    attested = await hand_over(world, AGENT, attestations={"bank": True})
    assert (attested["code"], attested["status"]) == ("COLLECTION_ATTESTATION_WEB_ONLY", 403)
    # "Not a payment of this invoice" is a person's word too.
    assert refused(await hand_over(world, AGENT, dismissedTransactionIds=[str(uuid4())]))[0] == "COLLECTION_ATTESTATION_WEB_ONLY"
    assert await cases(world) == []

  async def test_asks_a_person_to_attest_a_bank_not_synced_in_24_hours_and_refuses_an_agent(self, world: CaseWorld) -> None:
    await world.set("bank_connections", world.bank, last_synced_at=OPENED_AT - timedelta(hours=30))
    assert refused(await hand_over(world)) == ("COLLECTION_ATTESTATION_REQUIRED", {"attestations": ["bank"]})
    assert refused(await hand_over(world, AGENT))[0] == "COLLECTION_BANK_STALE"
    registered(await hand_over(world, attestations={"bank": True}))
    [case] = await cases(world)
    assert (case["bank_check"]["outcome"], case["bank_check"]["attested_by"]) == ("stale", str(world.user))

  async def test_needs_the_import_attestation_for_an_invoice_without_delivery_history_which_an_agent_cannot_give(self, world: CaseWorld) -> None:
    # An archived delivery is never deleted: the invoice handed over is one that never had any.
    world.invoice = str(
      await insert_invoice(
        world.session,
        world.company,
        world.user,
        status="sent",
        invoice_number="20261043",
        customer_id=UUID(world.customer),
        invoice_date=date(2026, 8, 1),
        due_date=date(2026, 8, 31),
        subtotal=Decimal(1000),
        vat_amount=Decimal(250),
        total=Decimal(1250),
        remaining_amount=Decimal(1250),
      )
    )
    missing = {"attestations": ["imported"]}
    assert refused(await hand_over(world)) == ("COLLECTION_ATTESTATION_REQUIRED", missing)
    assert refused(await hand_over(world, AGENT)) == ("COLLECTION_ATTESTATION_WEB_ONLY", missing)
    registered(await hand_over(world, attestations={"imported": True}))
    [case] = await cases(world)
    assert (case["bank_check"]["delivered_outcome"], case["bank_check"]["imported_attestation"]) == ("attested", True)

  async def test_refuses_an_ineligible_invoice_with_its_checklist(self, world: CaseWorld) -> None:
    await world.set("invoices", world.invoice, due_date=date(2026, 10, 30))
    assert blocked_by(await hand_over(world)) == ["elig_not_overdue"]

  async def test_starts_at_the_inkassokrav_when_no_reminder_fee_is_agreed_and_refuses_a_reminder_asked_for_by_name(self, world: CaseWorld) -> None:
    await world.set("collection_connections", (await world.connection())["id"], reminder_fee_terms_since=None)
    assert refused(await hand_over(world, startStep="reminder")) == ("COLLECTION_REMINDER_FEE_NOT_AGREED", {"start_step": "reminder"})
    assert (await cases(world), world.adapter.sent("open_case")) == ([], [])

    registered(await hand_over(world))
    [request] = world.adapter.sent("open_case")
    assert (request["startStep"], request["reminderFeeAgreed"]) == ("collection", False)

  async def test_refuses_a_customer_marked_never_to_collection_before_anything_is_reserved_or_sent(self, world: CaseWorld) -> None:
    await world.set("customers", world.customer, collections_excluded=True)
    assert blocked_by(await hand_over(world)) == ["debtor_excluded"]
    assert (await cases(world), world.adapter.sent("open_case")) == ([], [])

  async def test_reports_earlier_payments_including_what_the_previous_system_recorded_without_a_payment_row(self, world: CaseWorld) -> None:
    payment_id = str(uuid4())
    await world.run(
      """INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount)
         VALUES (CAST(:id AS uuid), :u, :c, CAST(:i AS uuid), '2026-09-10', 300)""",
      id=payment_id,
      u=world.user,
      c=world.company,
      i=world.invoice,
    )
    await world.set(
      "invoices",
      world.invoice,
      status="partially_paid",
      paid_amount=Decimal(500),
      paid_at=datetime(2026, 9, 1, tzinfo=UTC),
      remaining_amount=Decimal(750),
    )
    registered(await hand_over(world, expectedRemaining=750))
    [request] = world.adapter.sent("open_case")
    assert request["priorPayments"] == [
      {"paymentRef": payment_id, "date": "2026-09-10", "amount": 300},
      {"paymentRef": f"{world.invoice}:prior", "date": "2026-09-01", "amount": 200},
    ]
    assert request["invoice"]["claimRemaining"] == 750

  async def test_hands_over_a_swedish_customer_whose_country_is_stored_as_a_name_with_the_debtor_address_in_iso_code(self, world: CaseWorld) -> None:
    await world.set("customers", world.customer, country="Sverige")
    registered(await hand_over(world))
    [request] = world.adapter.sent("open_case")
    assert request["debtor"]["address"]["countryCode"] == "SE"

  async def test_sends_a_consumer_personnummer_in_transit_only(self, world: CaseWorld) -> None:
    await make_consumer(world, "19800101-1231")
    world.adapter.open_failures.append(retryable_error())
    outcome = await hand_over(world)
    assert (outcome["ok"], outcome["registered"]) == (True, False)
    [request] = world.adapter.sent("open_case")
    debtor = request["debtor"]
    assert (debtor["kind"], debtor["personalNumber"], debtor["orgNumber"]) == ("private", "198001011231", None)
    [case] = await cases(world)
    stored = case["submission_request"]
    # The PDF's bytes stay in the archive.
    assert stored["request"]["document"]["base64"] == ""
    assert "198001011231" not in json.dumps(stored, default=str)
    assert TEST_DOCUMENT.base64 not in json.dumps(stored, default=str)
    assert (stored["personalNumberSent"], stored["documentId"]) == (True, TEST_DOCUMENT.document_id)

  async def test_hands_a_consumer_over_without_a_personnummer(self, world: CaseWorld) -> None:
    await make_consumer(world, None)
    registered(await hand_over(world))
    [request] = world.adapter.sent("open_case")
    assert (request["debtor"]["kind"], request["debtor"]["personalNumber"]) == ("private", None)

  async def test_leaves_a_timed_out_handover_submitted_and_the_retry_repeats_the_exact_request_with_the_same_key(
    self, world: CaseWorld, opened: list[Any]
  ) -> None:
    await make_consumer(world, "19800101-1231")
    world.adapter.open_failures.append(retryable_error())
    first = await hand_over(world)
    assert (first["ok"], first["registered"]) == (True, False)
    [case] = await cases(world)
    assert (case["submission_status"], case["sync_error"], case["is_open"]) == ("submitted", "CONNECTOR_UNREACHABLE", True)
    assert opened == []

    world.now += timedelta(minutes=5)
    retried = await retry_submitted_case(world.session, case["id"], now=world.now, adapter_for=lambda _route: world.adapter)
    assert retried is not None and retried.registered
    sent, repeated = world.adapter.sent("open_case")
    assert repeated == sent
    [case] = await cases(world)
    assert (case["submission_status"], case["submission_request"], case["sync_error"], case["submission_attempts"]) == ("registered", None, None, 2)
    assert len(opened) == 1

  async def test_closes_a_refused_handover_as_failed_and_answers_with_the_provider_code(self, world: CaseWorld) -> None:
    world.adapter.open_failures.append(refused_error())
    outcome = await hand_over(world)
    assert (outcome["ok"], outcome["code"], outcome["status"]) == (False, "CONNECTOR_COLLECTIONS_DEBTOR_INVALID", 422)
    [case] = await cases(world)
    assert (case["submission_status"], case["is_open"], case["submission_request"]) == ("failed", False, None)
    assert case["sync_error"] == "CONNECTOR_COLLECTIONS_DEBTOR_INVALID"
    trail = await read_rows(world.session, "SELECT kind, label FROM collection_case_events WHERE company_id = :c", c=world.company)
    assert trail == [{"kind": "sync_error", "label": "CONNECTOR_COLLECTIONS_DEBTOR_INVALID"}]
    # A new handover of the same invoice is a new case.
    registered(await hand_over(world))
    assert len(await cases(world)) == 2

  async def test_never_closes_a_handover_the_provider_may_hold_an_unreadable_answer_stays_submitted(self, world: CaseWorld) -> None:
    world.adapter.open_failures.append(CollectionsError("shape", code="CONNECTOR_PROTOCOL_ERROR", retryable=False))
    outcome = await hand_over(world)
    assert (outcome["ok"], outcome["registered"]) == (True, False)
    [case] = await cases(world)
    assert (case["submission_status"], case["is_open"], case["sync_error"]) == ("submitted", True, "CONNECTOR_PROTOCOL_ERROR")
    for code, stays in (("CONNECTOR_IDEMPOTENCY_MISMATCH", True), ("CONNECTOR_COLLECTIONS_DEBTOR_INVALID", False)):
      assert submission_stays_open(CollectionsError("x", code=code, retryable=False)) is stays

  async def test_refuses_a_second_handover_while_the_first_is_open(self, world: CaseWorld) -> None:
    registered(await hand_over(world))
    assert blocked_by(await hand_over(world)) == ["elig_open_case"]
    assert len(world.adapter.sent("open_case")) == 1

  async def test_refuses_a_second_handover_while_the_provider_closed_the_first_as_paid_and_the_payment_is_not_booked(self, world: CaseWorld) -> None:
    case = registered(await hand_over(world))
    # The provider collected the claim and closed the case; the books still show the invoice owed.
    await world.set("collection_cases", case["id"], is_open=False, stage="closed_paid", close_reason="paid", actions=[], closed_at=world.now)
    assert blocked_by(await hand_over(world)) == ["elig_collected_unbooked"]
    assert len(await cases(world)) == 1

  async def test_answers_unavailable_before_reserving_when_the_installation_has_no_adapter_for_the_route(self, world: CaseWorld) -> None:
    assert refused(await hand_over(world, {"adapter_for": lambda _route: None}))[0] == "COLLECTIONS_UNAVAILABLE"
    assert await cases(world) == []

  async def test_starts_reminders_on_the_claim_the_provider_watches_instead_of_opening_a_second_case(self, world: CaseWorld) -> None:
    watched = await world.delivered_claim()
    world.now += timedelta(minutes=2)
    outcome = await hand_over_invoice(world.deps(), {"invoiceId": world.invoice, "expectedRemaining": 1250, "startStep": "reminder"})
    assert outcome["ok"] is True, outcome
    assert (outcome["case"]["id"], outcome["case"]["stage"]) == (watched["id"], "reminder")
    assert world.adapter.sent("open_case") == []
    [case] = await cases(world)
    assert case["last_bank_checked_at"] is not None


class TestPriorPaymentsFor:
  @pytest.mark.parametrize("amount", [-5, 5])
  async def test_refuses_a_history_it_cannot_report_a_negative_row_or_rows_above_what_was_paid(self, amount: int) -> None:
    invoice = {"id": "inv", "paid_amount": Decimal(0), "paid_at": None, "invoice_date": "2026-08-01"}
    assert prior_payments_for(invoice, [{"id": "p", "payment_date": "2026-09-01", "amount": Decimal(amount)}]) is None


class TestAHandoverThatStopsHalfWay:
  async def test_the_submitted_case_is_committed_before_the_provider_is_called(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider acts on the call: nothing that fails later in the request may take the claim out of the ledger."""
    order: list[str] = []
    commit, send = world.session.commit, world.adapter.open_case

    async def committing() -> None:
      order.append(f"commit {[c['submission_status'] for c in await cases(world)]}")
      await commit()

    async def sending(ctx: CollectionsCallContext, request: Input) -> Answer:
      order.append("send")
      return await send(ctx, request)

    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(world.session, "commit", committing)
    monkeypatch.setattr(world.adapter, "open_case", sending)
    assert (await hand_over(world))["registered"] is True
    assert order[:2] == ["commit ['submitted']", "send"]

  async def test_a_retry_without_an_adapter_raises_and_leaves_the_case_submitted(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider may already hold the claim: a missing connector key neither closes the case nor erases its retry payload."""
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)
    world.adapter.open_failures.append(retryable_error())
    await hand_over(world)
    [before] = await cases(world)

    with pytest.raises(CollectionsError) as raised:
      await retry_submitted_case(world.session, before["id"], now=world.now, adapter_for=lambda _route: None)
    assert raised.value.code == "COLLECTIONS_UNAVAILABLE"
    [case] = await cases(world)
    assert (case["submission_status"], case["is_open"], case["submission_attempts"]) == ("submitted", True, 2)
    assert case["submission_request"] == before["submission_request"] is not None

  async def test_a_missing_pdf_releases_the_reservation(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(*_: Any, **__: Any) -> None:
      raise HandoverDocumentError("COLLECTION_DOCUMENT_UNAVAILABLE", "gone")

    monkeypatch.setattr(collections_open_case, "resolve_handover_document", unavailable)
    assert (await hand_over(world))["code"] == "COLLECTION_DOCUMENT_UNAVAILABLE"
    assert (await cases(world), world.adapter.calls) == ([], [])


class TestTheDocument:
  async def test_a_send_whose_archive_cannot_be_read_is_rendered_archived_and_sent_and_reads_back_the_same(self, world: CaseWorld) -> None:
    await upsert_settings(world.session, world.company, world.user, company_name="Testbolaget AB", bankgiro="5050-1055")
    outcome = await hand_over(world)
    assert outcome["ok"] is True, outcome
    [request] = world.adapter.sent("open_case")
    document = request["document"]
    [archived] = await read_rows(
      world.session, "SELECT * FROM document_attachments WHERE company_id = :c AND sha256_hash = :h", c=world.company, h=document["sha256"]
    )
    assert (archived["file_name"], archived["upload_source"]) == (document["filename"], "system")
    read = await read_archived_document(world.session, world.company, archived["id"], document["sha256"])
    assert read.base64 == document["base64"]
    assert read.base64.startswith("JVBERi")
    with pytest.raises(HandoverDocumentError, match="recorded hash"):
      await read_archived_document(world.session, world.company, archived["id"], "0" * 64)
