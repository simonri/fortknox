"""Port of src/app/api/invoices/[id]/peppol/send/__tests__/route.test.ts (42 cases): POST /invoices/{id}/peppol/send,
the door over api.invoices.peppol_send_service.send_invoice_via_peppol.

The TS queued the user-client reads (sandbox flag, invoice, company settings, the stage RPC) and the service-role
reads (access row, send count, latest submission), echoed the lifecycle RPC, and mocked markInvoiceSentAndBook,
restoreUnbookedDraft and finishIssuedInvoice. Here the rows are real: the invoice with its line and customer, the
company settings, the Peppol access grant, earlier deliveries; the stage RPC runs as its SQL body (owner_fakes, while it
is peppol's stub) unless a case scripts the delivery it answers, and the issuance runs for real (a draft is booked)
with spies recording the calls. The lifecycle RPC (record_peppol_delivery_event, peppol's stub) is a recorder that
echoes the event onto the staged delivery, as the TS's serviceRpcEcho did. A registered fake transport stands in for
the access point, as the TS registered makeTransport().
"""

import base64
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import document_service
from api.bookkeeping import service as bookkeeping_service
from api.bookkeeping.rows import pg_row
from api.dimensions.errors import MandatoryDimensionMissingError
from api.invoices import issue_and_book, peppol_send_service, peppol_transport
from api.invoices.peppol_delivery import DELIVERY_SUMMARY_COLUMNS
from api.invoices.peppol_transport import PeppolParticipant, PeppolRecipientLookup, PeppolSubmission, PeppolSubmissionReceipt, PeppolTransportError
from api.invoices.transports.connector import ConnectorTransportDeps, create_connector_peppol_transport
from api.models.user import User
from api.parties.rpc import RpcError
from api.peppol import service as peppol_service
from api.settings import settings
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing import connector_fakes
from api.tests.invoicing.conftest import insert_customer, insert_draft_entry, insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.peppol_rows import insert_delivery
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("11111111-1111-4111-8111-111111111111")
URL = f"/invoices/{INVOICE_ID}/peppol/send"
LOOKUP_AT = "2026-08-21T10:00:01.000Z"
ACCEPTED_AT = "2026-08-21T10:00:02.000Z"


# ── the access point ─────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class FakeTransport:
  """makeTransport(): the lookup answers a reachable participant (or `lookup`, an answer or an error to raise); each
  submit takes the next of `submit_results` (an error is raised), then `submit_default`."""

  provider: str = "qvalia"
  tenant_id: str = "SE5560000000"
  lookup: Any = None
  submit_results: list[Any] = field(default_factory=list)
  submit_default: Any = None
  lookups: list[PeppolParticipant] = field(default_factory=list)
  submissions: list[PeppolSubmission] = field(default_factory=list)

  async def lookup_recipient(self, participant: PeppolParticipant) -> PeppolRecipientLookup:
    self.lookups.append(participant)
    if isinstance(self.lookup, BaseException):
      raise self.lookup
    if self.lookup is not None:
      return self.lookup
    return PeppolRecipientLookup(reachable=True, participant=PeppolParticipant(scheme="0007", identifier="5566778899"), checked_at=LOOKUP_AT)

  async def submit(self, submission: PeppolSubmission) -> PeppolSubmissionReceipt:
    self.submissions.append(submission)
    result = self.submit_results.pop(0) if self.submit_results else self.submit_default
    if isinstance(result, BaseException):
      raise result
    return result or PeppolSubmissionReceipt(
      provider="qvalia", provider_submission_id="int-1", idempotency_key=submission.idempotency_key, tenant_reference=str(INVOICE_ID), accepted_at=ACCEPTED_AT
    )

  async def verify_webhook(self, *, headers: Any, raw_body: bytes) -> list[Any]:
    return []

  async def retrieve_evidence(self, provider_submission_id: str) -> list[Any]:
    return []


def connector_failure(code: str, retryable: bool, detail: str | None = None) -> PeppolTransportError:
  return PeppolTransportError("Connector: hosted refusal", retryable=retryable, code=code, detail=detail)


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
  monkeypatch.setattr(peppol_transport, "_transports", {})


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
  fake = FakeTransport()
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "qvalia")
  peppol_transport.register_peppol_transport(fake)
  return fake


# ── the lifecycle RPC, the stage RPC's scripted answers, the issuance spies ──────────────────────────────────────


class Lifecycle:
  """record_peppol_delivery_event: every call recorded, the event echoed onto its staged delivery."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    # A status whose event the database refuses (a statement error inside the RPC).
    self.refuse: str | None = None

  async def __call__(self, session: AsyncSession, **event: Any) -> dict[str, Any]:
    self.calls.append(event)
    if event["normalized_status"] == self.refuse:
      await session.execute(text("SELECT 1 / 0"))
    row = (
      (
        await session.execute(
          text(f"SELECT {DELIVERY_SUMMARY_COLUMNS} FROM peppol_deliveries WHERE company_id = CAST(:c AS uuid) AND idempotency_key = CAST(:k AS uuid)"),
          {"c": str(event["company_id"]), "k": str(event["idempotency_key"])},
        )
      )
      .mappings()
      .one()
    )
    return {
      **pg_row(row),
      "provider": event["provider"],
      "provider_submission_id": event["provider_submission_id"],
      "status": event["normalized_status"],
      "status_at": event["occurred_at"],
      "status_detail": event["detail"],
      "terminal_at": event["occurred_at"] if event["is_terminal"] else None,
    }

  @property
  def statuses(self) -> list[str]:
    return [c["normalized_status"] for c in self.calls]

  @property
  def last(self) -> dict[str, Any]:
    return self.calls[-1]


class Issuance:
  """Spies on mark_invoice_sent_and_book, restore_unbooked_draft and finish_issued_invoice (the real ones run), with
  the order they ran in next to the transport's submit."""

  def __init__(self) -> None:
    self.order: list[str] = []
    self.mark_sent = 0
    self.restored: list[tuple[str, str]] = []
    self.finished: list[dict[str, Any]] = []


@pytest.fixture
def lifecycle(monkeypatch: pytest.MonkeyPatch) -> Lifecycle:
  fake = Lifecycle()
  monkeypatch.setattr(peppol_service, "record_peppol_delivery_event", fake)
  return fake


@pytest.fixture
def issuance(monkeypatch: pytest.MonkeyPatch, transport: FakeTransport) -> Issuance:
  spies = Issuance()
  real_mark, real_restore, real_finish, real_submit = (
    peppol_send_service.mark_invoice_sent_and_book,
    peppol_send_service.restore_unbooked_draft,
    peppol_send_service.finish_issued_invoice,
    transport.submit,
  )

  async def mark(*args: Any, **kwargs: Any) -> Any:
    spies.order.append("mark_sent")
    spies.mark_sent += 1
    return await real_mark(*args, **kwargs)

  async def restore(session: AsyncSession, company_id: Any, invoice_id: str, log: Any = None) -> bool:
    spies.restored.append((str(company_id), invoice_id))
    return await real_restore(session, company_id, invoice_id, log)

  async def finish(*args: Any, **kwargs: Any) -> Any:
    spies.order.append("finish")
    spies.finished.append(kwargs)
    return await real_finish(*args, **kwargs)

  async def submit(submission: PeppolSubmission) -> PeppolSubmissionReceipt:
    spies.order.append("submit")
    return await real_submit(submission)

  monkeypatch.setattr(peppol_send_service, "mark_invoice_sent_and_book", mark)
  monkeypatch.setattr(peppol_send_service, "restore_unbooked_draft", restore)
  monkeypatch.setattr(peppol_send_service, "finish_issued_invoice", finish)
  monkeypatch.setattr(transport, "submit", submit)
  return spies


def stage_answers(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | BaseException) -> None:
  """The stage RPC answers this delivery (merged onto the row it really staged) or raises this error."""
  real = peppol_send_service.stage_peppol_delivery_as_actor

  async def stage(session: AsyncSession, company_id: Any, invoice_id: str, actor_id: Any, document: Any) -> dict[str, Any]:
    if isinstance(answer, BaseException):
      raise answer
    return {**await real(session, company_id, invoice_id, actor_id, document), **answer}

  monkeypatch.setattr(peppol_send_service, "stage_peppol_delivery_as_actor", stage)


# ── rows ─────────────────────────────────────────────────────────────────────────────────────────────────────────


async def seed_company(session: AsyncSession, company: UUID, user: User, *, sandbox: bool = False, fiscal_period: bool = True, **settings_: Any) -> None:
  await upsert_settings(
    session,
    company,
    user.id,
    company_name="Säljare AB",
    entity_type="aktiebolag",
    org_number="556016-0680",
    vat_number="SE556016068001",
    bankgiro="991-2346",
    address_line1="Testgatan 1",
    postal_code="111 22",
    city="Stockholm",
    country="SE",
    vat_registered=True,
    f_skatt=True,
    accounting_method="accrual",
    is_sandbox=sandbox,
    **settings_,
  )
  if fiscal_period:
    await insert_fiscal_period(session, user.id, company)


async def seed_invoice(
  session: AsyncSession, company: UUID, user: User, *, org_number: str = "556677-8899", vat_number: str = "SE556677889901", **overrides: Any
) -> None:
  """invoiceRow(): F-2026-42 of 2026-08-13, sent, 100 + 25 moms, buyer reference KST-100, one 'Rådgivning' line."""
  customer = await insert_customer(
    session,
    company,
    user.id,
    "Kund AB",
    customer_type="swedish_business",
    org_number=org_number,
    vat_number=vat_number,
    address_line1="Storgatan 1",
    postal_code="111 22",
    city="Stockholm",
    country="SE",
  )
  values: dict[str, Any] = {
    "status": "sent",
    "invoice_number": "F-2026-42",
    "invoice_date": date(2026, 8, 13),
    "due_date": date(2026, 9, 12),
    "subtotal": Decimal(100),
    "vat_amount": Decimal(25),
    "total": Decimal(125),
    "remaining_amount": Decimal(125),
    "vat_treatment": "standard_25",
    "your_reference": "KST-100",
    **overrides,
  }
  await insert_invoice(session, company, user.id, id=INVOICE_ID, customer_id=customer, **values)
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, line_type, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
      VALUES (:i, 0, 'product', 'Rådgivning', 1, 'tim', 100, 100, 25, 25)
    """),
    {"i": INVOICE_ID},
  )


async def grant_access(session: AsyncSession, company: UUID, user: User, max_sends: int | None = 50, sent: int = 0) -> None:
  """Peppol access is per company: the grant, and `sent` transmissions already handed to the access point."""
  await session.execute(
    text("INSERT INTO peppol_access (company_id, status, max_sends, enabled_at) VALUES (:c, 'enabled', :m, now())"), {"c": company, "m": max_sends}
  )
  for _ in range(sent):
    await insert_delivery(session, company, user.id)


async def ready(session: AsyncSession, company: UUID, user: User, **invoice: Any) -> None:
  """A real company with access, and the invoice staged on send (stageInvoice())."""
  await seed_company(session, company, user, defer_invoice_booking=invoice.pop("defer_invoice_booking", False))
  await grant_access(session, company, user)
  await seed_invoice(session, company, user, **invoice)


def refusals(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The 'peppol send refused' lines, without the request context the route's logger binds."""
  return [{k: v for k, v in entry.items() if k in ("invoiceId", "code", "issues")} for entry in logs if entry.get("event") == "peppol send refused"]


async def send(client: httpx.AsyncClient) -> httpx.Response:
  return await client.post(URL)


# ── POST /invoices/{id}/peppol/send ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("lifecycle")
class TestPeppolSend:
  async def test_returns_401_when_the_caller_is_not_authenticated(self, app: FastAPI, transport: FakeTransport) -> None:
    assert (await anonymous(app, "POST", URL)).status_code == 401

  async def test_returns_400_for_an_invalid_invoice_id(self, client: httpx.AsyncClient, company: UUID, transport: FakeTransport) -> None:
    response = await client.post("/invoices/nope/peppol/send")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_refuses_truthfully_when_no_access_point_is_switched_on(self, client: httpx.AsyncClient, company: UUID) -> None:
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "PEPPOL_TRANSPORT_UNAVAILABLE"
    assert body["error"]["details"]["reason"] == "provider_selection_required"
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_TRANSPORT_UNAVAILABLE"}]

  async def test_refuses_the_demo_company_before_it_can_reach_the_access_point(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await seed_company(session, company, user, sandbox=True)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_SANDBOX_NOT_ALLOWED"
    assert error["message"] == "Peppol-sändning är inte tillgänglig i demobolaget. Skapa ett riktigt konto för att skicka e-fakturor."
    assert error["message_en"] == "Peppol sending is not available in the demo company. Create a real account to send e-invoices."
    assert (transport.lookups, transport.submissions) == ([], [])
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_SANDBOX_NOT_ALLOWED"}]

  async def test_refuses_a_company_without_a_peppol_grant_before_touching_the_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await seed_company(session, company, user)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PEPPOL_ACCESS_REQUIRED"
    assert transport.submissions == []
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_ACCESS_REQUIRED"}]

  async def test_refuses_once_the_company_has_used_its_sending_cap(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await seed_company(session, company, user)
    await grant_access(session, company, user, max_sends=5, sent=5)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_SEND_LIMIT_REACHED"
    assert (error["details"]["max_sends"], error["details"]["sent_count"]) == (5, 5)
    assert transport.submissions == []
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_SEND_LIMIT_REACHED"}]

  async def test_returns_404_when_the_invoice_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await seed_company(session, company, user)
    await grant_access(session, company, user)
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_invoice(session, other, user.id, id=INVOICE_ID, status="sent", invoice_number="F-2026-42")
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "INVOICE_NOT_FOUND"
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "INVOICE_NOT_FOUND"}]

  async def test_rejects_cancelled_and_proforma_invoices_with_a_state_conflict(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user, status="cancelled")
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PEPPOL_SEND_INVALID_STATUS"
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_SEND_INVALID_STATUS"}]

  async def test_logs_which_bis_preflight_rule_stopped_the_send(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user, your_reference=None)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert transport.lookups == []
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "VALIDATION_ERROR", "issues": ["BUYER_REFERENCE_REQUIRED"]}]

  async def test_names_the_missing_fiscal_year_when_the_stage_rpc_has_no_retention_basis_for_the_invoice_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    await seed_company(session, company, user, fiscal_period=False)
    await grant_access(session, company, user)
    await seed_invoice(session, company, user)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_FISCAL_PERIOD_MISSING"
    assert error["details"]["invoice_date"] == "2026-08-13"
    assert transport.lookups == []
    assert lifecycle.calls == []
    assert refusals(logs) == [{"invoiceId": str(INVOICE_ID), "code": "PEPPOL_FISCAL_PERIOD_MISSING"}]

  async def test_keeps_the_generic_mapping_for_the_stage_rpcs_other_p0002(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    stage_answers(monkeypatch, RpcError("invoice not found or not eligible for Peppol staging", "P0002"))
    with capture_logs() as logs:
      response = await send(client)
    assert response.json()["error"]["code"] != "PEPPOL_FISCAL_PERIOD_MISSING"
    assert refusals(logs) == []

  async def test_stops_before_the_network_when_the_recipient_has_no_peppol_registration(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.lookup = PeppolRecipientLookup(
      reachable=False, participant=PeppolParticipant(scheme="0007", identifier="5566778899"), checked_at=LOOKUP_AT, reason_code="participant_not_registered"
    )
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_RECIPIENT_NOT_REACHABLE"
    assert (error["details"]["identifier"], error["details"]["reason"]) == ("5566778899", "participant_not_registered")
    assert transport.submissions == []
    assert lifecycle.calls == []

  async def test_answers_502_and_records_nothing_terminal_when_the_lookup_itself_fails_transiently(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.lookup = connector_failure("CONNECTOR_UNREACHABLE", True, "ECONNRESET")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_LOOKUP_FAILED"
    assert error["details"] == {"reason": "ECONNRESET", "code": "CONNECTOR_UNREACHABLE"}
    assert transport.submissions == []
    assert lifecycle.calls == []

  async def test_answers_502_too_when_the_lookup_failure_is_not_retryable_a_lookup_is_never_a_document_verdict(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.lookup = connector_failure("CONNECTOR_PROTOCOL_ERROR", False, "participant: Required")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert (error["code"], error["details"]["code"]) == ("PEPPOL_LOOKUP_FAILED", "CONNECTOR_PROTOCOL_ERROR")
    assert lifecycle.calls == []

  async def test_keeps_the_generic_handling_when_the_lookup_throws_something_that_is_not_a_transport_error(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    transport.lookup = RuntimeError("boom")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 500
    assert response.json()["error"]["code"] != "PEPPOL_LOOKUP_FAILED"

  async def test_looks_up_submits_the_staged_xml_and_records_the_lifecycle_for_an_already_issued_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle, issuance: Issuance
  ) -> None:
    await ready(session, company, user)
    with capture_logs() as logs:
      response = await send(client)
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "private, no-store"
    data = response.json()["data"]
    assert (data["network_submitted"], data["already_submitted"], data["invoice_status"], data["issuance"]) == (True, False, "sent", None)
    assert data["recipient"] == {"scheme": "0007", "identifier": "5566778899"}
    assert (data["delivery"]["status"], data["delivery"]["provider"], data["delivery"]["provider_submission_id"]) == ("submission_accepted", "qvalia", "int-1")

    assert transport.lookups == [PeppolParticipant(scheme="0007", identifier="5566778899")]
    [submission] = transport.submissions
    assert submission.idempotency_key == data["delivery"]["idempotency_key"]
    assert submission.tenant_reference == str(company)
    assert submission.sender == PeppolParticipant(scheme="0007", identifier="5560160680")
    assert submission.recipient == PeppolParticipant(scheme="0007", identifier="5566778899")
    assert (submission.content_type, submission.filename) == ("application/xml", "peppol-invoice-F-2026-42.xml")
    assert "<cbc:ID>F-2026-42</cbc:ID>" in submission.document

    assert lifecycle.statuses == ["recipient_verified", "submitting", "submission_accepted"]
    # The transport's own label, the one its later events carry.
    assert {c["provider_tenant_id"] for c in lifecycle.calls} == {transport.tenant_id}
    assert issuance.mark_sent == 0
    assert refusals(logs) == []

  async def test_records_a_send_through_the_connector_under_the_connector_label_whatever_account_number_the_environment_holds(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, lifecycle: Lifecycle, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Hosted in connector mode: no Qvalia keys, so the connector is the only transport. A leftover account number must
    # not become the row's label: the status polls carry 'connector' and the lifecycle RPC would refuse them.
    connector_fakes.install(monkeypatch)
    monkeypatch.setattr(settings, "QVALIA_ACCOUNT_REG_NO", "SE5595386219")
    answers = [
      {"reachable": True, "participant": {"scheme": "0007", "identifier": "5566778899"}, "capabilities": [], "checkedAt": "2026-09-29T10:00:01.000Z"},
      {"provider": "qvalia", "providerSubmissionId": "int-1", "idempotencyKey": "k", "tenantReference": "company-1", "acceptedAt": "2026-09-29T10:00:02.000Z"},
    ]

    async def fetch(_url: str, _init: Any) -> httpx.Response:
      return httpx.Response(200, json=answers.pop(0))

    peppol_transport.register_peppol_transport(
      create_connector_peppol_transport(
        {"baseUrl": "https://connect.example.test/api/connect/peppol", "key": "gnubok_ck_test"}, ConnectorTransportDeps(fetch=fetch)
      )
    )
    await ready(session, company, user)

    response = await send(client)

    assert response.status_code == 201
    delivery = response.json()["data"]["delivery"]
    assert (delivery["provider"], delivery["provider_submission_id"], delivery["status"]) == ("connector", "int-1", "submission_accepted")
    assert lifecycle.statuses == ["recipient_verified", "submitting", "submission_accepted"]
    for event in lifecycle.calls:
      assert (event["provider"], event["provider_tenant_id"]) == ("connector", "connector")

  async def test_issues_and_books_a_draft_before_the_network_gets_it_then_finishes_it_once_accepted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, issuance: Issuance
  ) -> None:
    await ready(session, company, user, status="draft")
    response = await send(client)
    assert response.status_code == 201
    data = response.json()["data"]
    invoice = await invoice_row(session, INVOICE_ID)
    assert invoice["journal_entry_id"] is not None
    assert (data["invoice_status"], data["journal_entry_id"], data["issuance"]) == (
      "sent",
      str(invoice["journal_entry_id"]),
      {"ok": True, "partial_failures": []},
    )
    assert issuance.mark_sent == 1
    # The mark-sent tail (underlag, delivery record, invoice.sent) after acceptance.
    assert issuance.order == ["mark_sent", "submit", "finish"]
    [finished] = issuance.finished
    assert (finished["journal_entry_id"], finished["record_delivery"]) == (str(invoice["journal_entry_id"]), True)

  async def test_a_refused_lifecycle_write_after_acceptance_leaves_the_issued_and_booked_invoice_in_place(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    # Port-only: Accounted's lifecycle writes were separate requests, so a refused submit_accepted event answered
    # INTERNAL_ERROR with the draft already issued and booked. In one transaction the refusal must not take the
    # issuance (and its F-number) with it while the access point holds the document.
    lifecycle.refuse = "submission_accepted"
    await ready(session, company, user, status="draft")
    response = await send(client)
    assert response.status_code == 500
    assert len(transport.submissions) == 1
    invoice = await invoice_row(session, INVOICE_ID)
    assert (invoice["status"], invoice["invoice_number"]) == ("sent", "F-2026-42")
    assert invoice["journal_entry_id"] is not None

  async def test_a_refused_verifikat_transmits_nothing_the_engine_error_comes_back_and_the_draft_stays(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    transport: FakeTransport,
    issuance: Issuance,
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
      raise MandatoryDimensionMissingError([{"account_number": "3001", "sie_dim_no": "6", "dimension_name": "Projekt"}])

    monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", refuse)
    await ready(session, company, user, status="draft")
    response = await send(client)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "MANDATORY_DIMENSION_MISSING"
    assert transport.submissions == []
    assert issuance.finished == []
    assert (await invoice_row(session, INVOICE_ID))["status"] == "draft"

  async def test_replays_idempotently_when_the_exact_xml_was_already_handed_to_the_network(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    stage_answers(monkeypatch, {"provider": "qvalia", "provider_submission_id": "int-1", "status": "submission_accepted"})
    response = await send(client)
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["already_submitted"], data["network_submitted"]) == (True, True)
    assert (transport.lookups, transport.submissions) == ([], [])

  async def test_records_a_terminal_failure_and_answers_422_when_the_access_point_rejects_the_document(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle, issuance: Issuance
  ) -> None:
    transport.submit_default = PeppolTransportError("Qvalia rejected the document (422)", retryable=False, detail="BR-CO-10 Sum of invoice line net amount")
    await ready(session, company, user, status="draft")
    response = await send(client)
    assert response.status_code == 422
    # The draft was issued and booked before the submit, and a posted verifikat is never undone: it stays issued
    # (finished without a delivery record) and the failure says so, with the access point's own reason.
    error = response.json()["error"]
    journal_entry_id = str((await invoice_row(session, INVOICE_ID))["journal_entry_id"])
    assert error["code"] == "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE"
    assert error["message"] == (
      "Fakturan är utfärdad och bokförd, men Peppol-operatören tog inte emot den: BR-CO-10 Sum of invoice line net amount. "
      + "Rätta och skicka igen, eller skicka PDF:en via e-post."
    )
    assert error["message_en"] == (
      "The invoice is issued and booked, but the Peppol access point did not accept it: BR-CO-10 Sum of invoice line net amount. "
      + "Correct it and send again, or send the PDF by email."
    )
    assert error["details"] == {
      "reason": "BR-CO-10 Sum of invoice line net amount",
      "code": None,
      "invoice_status": "sent",
      "journal_entry_id": journal_entry_id,
    }
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"]) == ("submit_rejected", "failed", True)
    # status_detail is the provider's reason alone; the adapter's own message stays in the event's raw payload.
    assert last["detail"] == "BR-CO-10 Sum of invoice line net amount"
    assert (last["raw_payload"]["error"], last["raw_payload"]["code"]) == ("Qvalia rejected the document (422)", None)
    assert issuance.restored == []
    assert [(f["journal_entry_id"], f["record_delivery"]) for f in issuance.finished] == [(journal_entry_id, False)]

  async def test_a_draft_with_nothing_booked_goes_back_to_draft_when_the_access_point_rejects_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, issuance: Issuance
  ) -> None:
    transport.submit_default = PeppolTransportError("Qvalia rejected the document (422)", retryable=False, detail="BR-CO-10 Sum of invoice line net amount")
    await ready(session, company, user, status="draft", defer_invoice_booking=True)
    response = await send(client)
    assert response.status_code == 422
    error = response.json()["error"]
    # Nothing was issued: the old code, which says the invoice was not sent.
    assert error["code"] == "PEPPOL_SUBMISSION_REJECTED"
    assert error["message"] == "Peppol-operatören avvisade fakturan vid valideringen. Fakturan har inte skickats."
    assert issuance.restored == [(str(company), str(INVOICE_ID))]
    assert "invoice_status" not in error["details"]
    assert issuance.finished == []
    assert (await invoice_row(session, INVOICE_ID))["status"] == "draft"

  async def test_still_records_a_terminal_rejection_for_a_non_retryable_connector_upstream_error(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    # The access point refused the document.
    transport.submit_default = connector_failure("CONNECTOR_UPSTREAM_ERROR", False, "BR-CO-10 Sum of invoice line net amount")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 422
    error = response.json()["error"]
    # Issued before this send and still issued; no verifikat on the row, so the sentence does not claim one.
    assert error["code"] == "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE"
    assert error["message"] == (
      "Fakturan är utfärdad, men Peppol-operatören tog inte emot den: BR-CO-10 Sum of invoice line net amount. "
      + "Rätta och skicka igen, eller skicka PDF:en via e-post."
    )
    assert error["details"] == {
      "reason": "BR-CO-10 Sum of invoice line net amount",
      "code": "CONNECTOR_UPSTREAM_ERROR",
      "invoice_status": "sent",
      "journal_entry_id": None,
    }
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"]) == ("submit_rejected", "failed", True)

  async def test_records_a_retryable_failure_and_answers_502_when_the_hosted_service_is_unreachable(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.submit_default = connector_failure("CONNECTOR_UNREACHABLE", True)
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE"
    assert error["message"] == "Fakturan är utfärdad, men kunde inte skickas via Peppol just nu. Försök igen om en stund, eller skicka PDF:en via e-post."
    assert error["details"] == {"reason": None, "code": "CONNECTOR_UNREACHABLE", "invoice_status": "sent", "journal_entry_id": None}
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"]) == ("submit_failed", "retryable_failure", False)

  @pytest.mark.parametrize(
    "code",
    [
      "CONNECTOR_UNREACHABLE",
      "CONNECTOR_RATE_LIMITED",
      "CONNECTOR_LEDGER_FAILED",
      "CONNECTOR_UPSTREAM_UNCONFIGURED",
      "CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS",
      "CONNECTOR_UPSTREAM_ERROR",
      "HTTP_429",
      "HTTP_502",
    ],
  )
  async def test_a_retryable_hosted_answer_is_a_plain_failure_whatever_its_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle, code: str
  ) -> None:
    transport.submit_default = connector_failure(code, True, "busy")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE"
    assert error["details"] == {"reason": "busy", "code": code, "invoice_status": "sent", "journal_entry_id": None}
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"]) == ("submit_failed", "retryable_failure", False)

  @pytest.mark.parametrize(
    "code",
    [
      "CONNECTOR_PEPPOL_SENDER_NOT_REGISTERED",
      "CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED",
      "CONNECTOR_QUOTA_EXCEEDED",
      "CONNECTOR_SCOPE_MISSING",
      "CONNECTOR_KEY_INVALID",
      "CONNECTOR_KEY_SUSPENDED",
      "CONNECTOR_KEY_MISSING",
      "CONNECTOR_COMPANY_MISSING",
      "CONNECTOR_PATH_NOT_ALLOWED",
      "CONNECTOR_NOT_OWNED",
      "BAD_REQUEST",
      "CONNECTOR_PROTOCOL_ERROR",
      "HTTP_403",
      "HTTP_404",
    ],
  )
  async def test_a_coded_non_retryable_hosted_answer_is_a_precondition_and_stays_resendable(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle, code: str
  ) -> None:
    transport.submit_results = [connector_failure(code, False, "hosted detail")]
    await ready(session, company, user)
    first = await send(client)
    assert first.status_code == 409
    error = first.json()["error"]
    assert error["code"] == "PEPPOL_SEND_PRECONDITION_FAILED"
    assert error["details"] == {"reason": "hosted detail", "code": code, "invoice_status": "sent", "journal_entry_id": None}
    assert error["message"].startswith("Fakturan kunde inte skickas via Peppol ännu: ")
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"]) == ("submit_failed", "retryable_failure", False)
    assert "submit_rejected" not in [c["provider_event_code"] for c in lifecycle.calls]

    # Same XML again: the stage RPC hands back the non-terminal row and the route goes to the network a second time
    # instead of refusing.
    second = await send(client)
    assert second.status_code == 201
    assert len(transport.submissions) == 2
    assert second.json()["data"]["delivery"]["status"] == "submission_accepted"

  @pytest.mark.parametrize(
    ("code", "sv", "en"),
    [
      (
        "CONNECTOR_PEPPOL_SENDER_NOT_REGISTERED",
        "Fakturan kunde inte skickas via Peppol ännu: Bolagets Peppol-id är inte registrerat hos operatören. Slå på mottagning under "
        + "Inställningar > Kopplingar > E-faktura via Peppol, eller kontakta support.",
        "The invoice could not be sent via Peppol yet: The company's Peppol id is not registered with the access point. Switch on receiving under "
        + "Settings > Connections > E-invoicing via Peppol, or contact support.",
      ),
      (
        "CONNECTOR_SCOPE_MISSING",
        "Fakturan kunde inte skickas via Peppol ännu: Kopplingsnyckeln saknar Peppol-behörighet. Kontakta support.",
        "The invoice could not be sent via Peppol yet: The connector key lacks Peppol permission. Contact support.",
      ),
      (
        "CONNECTOR_QUOTA_EXCEEDED",
        "Fakturan kunde inte skickas via Peppol ännu: Kontots Peppol-platser är förbrukade. Hör av dig till support så öppnar vi fler.",
        "The invoice could not be sent via Peppol yet: The account has used its Peppol slots. Contact support and we will open more.",
      ),
    ],
  )
  async def test_composes_the_hosted_text_onto_the_prefix_when_the_registry_knows_the_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, code: str, sv: str, en: str
  ) -> None:
    transport.submit_default = connector_failure(code, False)
    await ready(session, company, user)
    error = (await send(client)).json()["error"]
    assert (error["message"], error["message_en"]) == (sv, en)

  async def test_falls_back_to_the_settings_pointer_for_a_code_the_registry_does_not_know(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    transport.submit_default = connector_failure("HTTP_403", False)
    await ready(session, company, user)
    error = (await send(client)).json()["error"]
    assert error["message"] == "Fakturan kunde inte skickas via Peppol ännu: kontrollera Peppol-inställningarna och försök igen."
    assert error["message_en"] == "The invoice could not be sent via Peppol yet: check the Peppol settings and try again."

  async def test_never_sends_over_a_failed_delivery_the_stage_rpc_hands_back(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # A database before the resend migration.
    await ready(session, company, user)
    stage_answers(monkeypatch, {"provider": "qvalia", "status": "failed", "status_detail": "BR-CO-10", "terminal_at": "2026-08-21T09:00:00.000Z"})
    response = await send(client)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PEPPOL_SUBMISSION_REJECTED"
    assert transport.submissions == []


# ── a resend after a failed delivery ─────────────────────────────────────────────────────────────────────────────


async def earlier_delivery(session: AsyncSession, company: UUID, user: User, **columns: Any) -> None:
  """An earlier delivery of this invoice that got a submission id at the access point (a different XML)."""
  await insert_delivery(
    session,
    company,
    user.id,
    invoice_id=INVOICE_ID,
    provider="qvalia",
    provider_submission_id="int-1",
    xml_payload="<Invoice>earlier</Invoice>",
    recipient_identifier="5566778899",
    **columns,
  )


@pytest.mark.usefixtures("lifecycle")
class TestPeppolResend:
  async def test_replaces_the_failed_submission_at_the_access_point_and_succeeds_as_a_new_delivery(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.submit_default = PeppolSubmissionReceipt(
      provider="qvalia", provider_submission_id="int-2", idempotency_key="", tenant_reference=str(company), accepted_at=ACCEPTED_AT
    )
    await ready(session, company, user)
    await earlier_delivery(session, company, user, status="failed", terminal_at=datetime(2026, 9, 29, 9, tzinfo=UTC))
    response = await send(client)
    assert response.status_code == 201
    data = response.json()["data"]
    assert (data["already_submitted"], data["delivery"]["status"], data["delivery"]["provider_submission_id"]) == (False, "submission_accepted", "int-2")
    [submission] = transport.submissions
    assert (str(submission.idempotency_key), submission.replaces_submission_id) == (data["delivery"]["idempotency_key"], "int-1")
    # Every lifecycle event lands on the new delivery, never on the failed one.
    assert {str(c["idempotency_key"]) for c in lifecycle.calls} == {data["delivery"]["idempotency_key"]}
    # The attempt records which submission it replaced.
    [attempt] = [c for c in lifecycle.calls if c["provider_event_code"] == "submit_attempt"]
    assert attempt["raw_payload"]["replaces_submission_id"] == "int-1"

  async def test_passes_no_replacement_when_the_invoice_now_goes_to_another_recipient(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    # The failed delivery went to 0007:5566778899; no submission to the new recipient exists.
    await ready(session, company, user, org_number="556999-9997", vat_number="SE556999999701")
    await earlier_delivery(session, company, user, status="failed", terminal_at=datetime(2026, 9, 29, 9, tzinfo=UTC))
    response = await send(client)
    assert response.status_code == 201
    [submission] = transport.submissions
    assert submission.recipient == PeppolParticipant(scheme="0007", identifier="5569999997")
    assert submission.replaces_submission_id is None

  async def test_never_replaces_a_submission_the_network_is_still_delivering(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user)
    await earlier_delivery(session, company, user, status="transport_succeeded")
    await send(client)
    [submission] = transport.submissions
    assert submission.replaces_submission_id is None

  async def test_refuses_an_invoice_the_buyer_rejected_via_peppol_before_any_network_call(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    transport: FakeTransport,
    lifecycle: Lifecycle,
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    await ready(session, company, user)
    stage_answers(
      monkeypatch,
      {
        "provider": "qvalia",
        "provider_submission_id": "int-1",
        "status": "business_rejected",
        "status_detail": "Fel referens",
        "terminal_at": "2026-09-29T09:00:00.000Z",
      },
    )
    response = await send(client)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_BUSINESS_REJECTED"
    assert error["message"] == "Mottagaren har avvisat fakturan via Peppol. Kreditera den och skapa en ny faktura."
    assert error["details"] == {"status": "business_rejected", "detail": "Fel referens"}
    assert (transport.lookups, transport.submissions, lifecycle.calls) == ([], [], [])

  async def test_answers_an_invoice_the_buyer_accepted_as_already_delivered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    stage_answers(
      monkeypatch, {"provider": "qvalia", "provider_submission_id": "int-1", "status": "business_accepted", "terminal_at": "2026-09-29T09:00:00.000Z"}
    )
    response = await send(client)
    assert response.status_code == 200
    assert response.json()["data"]["already_submitted"] is True
    assert transport.submissions == []


@pytest.mark.usefixtures("lifecycle")
class TestPeppolSendOwnCodes:
  async def test_ends_the_delivery_on_a_duplicate_invoice_number_and_answers_its_own_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, lifecycle: Lifecycle
  ) -> None:
    transport.submit_default = connector_failure("PEPPOL_DUPLICATE_INVOICE_NUMBER", False, "Duplicate Invoice, F-2026-42 request rejected!")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_DUPLICATE_INVOICE_NUMBER"
    assert error["message"] == "Mottagaren har redan en faktura med det här numret via Peppol. Behöver den rättas, kreditera den och skapa en ny faktura."
    assert (error["details"]["reason"], error["details"]["code"]) == ("Duplicate Invoice, F-2026-42 request rejected!", "PEPPOL_DUPLICATE_INVOICE_NUMBER")
    last = lifecycle.last
    assert (last["provider_event_code"], last["normalized_status"], last["is_terminal"], last["detail"]) == (
      "submit_rejected",
      "failed",
      True,
      "Duplicate Invoice, F-2026-42 request rejected!",
    )
    assert (last["raw_payload"]["error"], last["raw_payload"]["code"]) == ("Connector: hosted refusal", "PEPPOL_DUPLICATE_INVOICE_NUMBER")

  async def test_answers_the_connector_refusal_of_a_resend_with_its_own_code_not_the_settings_advice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    transport.submit_default = connector_failure("CONNECTOR_PEPPOL_RESEND_NOT_FAILED", False, "Access point status: processed")
    await ready(session, company, user)
    response = await send(client)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "CONNECTOR_PEPPOL_RESEND_NOT_FAILED"
    assert error["message"] == (
      "Peppol-operatören har inte rapporterat den tidigare leveransen som misslyckad, så fakturan skickas inte igen. "
      + "Vänta på leveransstatusen eller kontakta support."
    )
    assert (error["details"]["reason"], error["details"]["code"]) == ("Access point status: processed", "CONNECTOR_PEPPOL_RESEND_NOT_FAILED")


@pytest.mark.usefixtures("lifecycle")
class TestPeppolSendSaysWhatHappenedToTheInvoice:
  """What happened to the invoice when the network does not take it."""

  async def test_a_draft_that_stays_issued_and_booked_peppol_submission_failed_after_issue(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    transport.submit_default = connector_failure("CONNECTOR_UNREACHABLE", True)
    await ready(session, company, user, status="draft")
    response = await send(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE"
    assert error["message"] == (
      "Fakturan är utfärdad och bokförd, men kunde inte skickas via Peppol just nu. Försök igen om en stund, eller skicka PDF:en via e-post."
    )
    assert error["message_en"] == "The invoice is issued and booked, but could not be sent via Peppol right now. Try again shortly, or send the PDF by email."
    invoice = await invoice_row(session, INVOICE_ID)
    assert (error["details"]["invoice_status"], error["details"]["journal_entry_id"]) == ("sent", str(invoice["journal_entry_id"]))

  async def test_a_draft_put_back_with_nothing_booked_keeps_peppol_submission_failed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    transport.submit_default = connector_failure("CONNECTOR_UNREACHABLE", True)
    await ready(session, company, user, status="draft", defer_invoice_booking=True)
    error = (await send(client)).json()["error"]
    assert error["code"] == "PEPPOL_SUBMISSION_FAILED"
    assert error["message"] == "Peppol-operatören kunde inte nås just nu. Fakturan har inte skickats; försök igen om en stund."
    assert error["details"] == {"reason": None, "code": "CONNECTOR_UNREACHABLE"}

  async def test_an_invoice_issued_and_booked_before_the_send_says_so_from_its_own_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, issuance: Issuance
  ) -> None:
    transport.submit_default = connector_failure("CONNECTOR_UPSTREAM_ERROR", False, "BR-CO-10")
    await seed_company(session, company, user)
    await grant_access(session, company, user)
    entry = await insert_draft_entry(session, company, user.id, source_id=INVOICE_ID)
    await seed_invoice(session, company, user, status="overdue", journal_entry_id=entry)
    error = (await send(client)).json()["error"]
    assert error["code"] == "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE"
    assert error["message"] == (
      "Fakturan är utfärdad och bokförd, men Peppol-operatören tog inte emot den: BR-CO-10. Rätta och skicka igen, eller skicka PDF:en via e-post."
    )
    assert (error["details"]["invoice_status"], error["details"]["journal_entry_id"]) == ("overdue", str(entry))
    assert issuance.mark_sent == 0
    assert issuance.restored == []


async def attach(session: AsyncSession, company: UUID, user: User, name: str, content: bytes, mime: str = "application/pdf") -> str:
  """Archive a file and link it to the invoice; its storage path."""
  document = await document_service.upload_document(
    session, user.id, company, {"name": name, "buffer": content, "type": mime}, {"upload_source": "file_upload"}
  )
  await session.execute(
    text("INSERT INTO invoice_attachments (company_id, invoice_id, document_id) VALUES (:c, :i, CAST(:d AS uuid))"),
    {"c": company, "i": INVOICE_ID, "d": str(document["id"])},
  )
  return str(document["storage_path"])


async def staged_xml(session: AsyncSession) -> list[str]:
  return list((await session.execute(text("SELECT xml_payload FROM peppol_deliveries"))).scalars())


@pytest.mark.usefixtures("lifecycle")
class TestAttachmentsInsideTheEFaktura:
  """crm#1545. The archive is the test bucket; the draft proves nothing is numbered when a file stops the send."""

  DRAFT: ClassVar[dict[str, Any]] = {"status": "draft", "invoice_number": None}

  async def number(self, session: AsyncSession) -> str | None:
    return (await session.execute(text("SELECT invoice_number FROM invoices WHERE id = :i"), {"i": INVOICE_ID})).scalar_one()

  async def test_embeds_the_invoices_pdf_in_the_xml_it_stages_and_submits(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    # The archive takes links on a draft only, so the send issues it first.
    await ready(session, company, user, status="draft")
    content = b"%PDF-1.7 tidrapport"
    await attach(session, company, user, "Tidrapport.pdf", content)
    res = await send(client)
    assert res.status_code == 201
    [xml] = await staged_xml(session)
    encoded = base64.b64encode(content).decode()
    assert f'<cbc:EmbeddedDocumentBinaryObject mimeCode="application/pdf" filename="Tidrapport.pdf">{encoded}</cbc:EmbeddedDocumentBinaryObject>' in xml
    [submission] = transport.submissions
    assert submission.document == xml

  async def test_refuses_a_file_that_is_not_a_pdf_in_swedish_staging_and_sending_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, issuance: Issuance
  ) -> None:
    await ready(session, company, user, **self.DRAFT)
    await attach(session, company, user, "kvitto.png", b"\x89PNG\r\n\x1a\n" + bytes(16), "image/png")
    res = await send(client)
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (400, "VALIDATION_ERROR")
    assert "kvitto.png är ingen PDF" in error["message"]
    assert error["details"]["issues"][0]["code"] == "PEPPOL_ATTACHMENT_NOT_PDF"
    assert await staged_xml(session) == []
    assert (transport.lookups, transport.submissions, issuance.mark_sent) == ([], [], 0)
    assert await self.number(session) is None

  async def test_answers_the_archives_503_when_an_attachment_cannot_be_read_sending_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user, **self.DRAFT)
    path = await attach(session, company, user, "Tidrapport.pdf", b"%PDF-1.7 tidrapport")
    asked: list[str] = []

    async def unreadable(storage_path: str, _company_id: Any) -> Any:
      asked.append(storage_path)
      return SimpleNamespace(data=None)

    monkeypatch.setattr(bookkeeping_service, "download_document_object", unreadable)
    res = await send(client)
    assert (res.status_code, res.json()["error"]["code"]) == (503, "INVOICE_ATTACHMENT_LOAD_FAILED")
    assert asked == [path]
    assert transport.submissions == []
    assert await self.number(session) is None
