"""Port of src/lib/invoices/__tests__/peppol-delivery-sync.test.ts (7): the outbound status poll (invoicing.api.09).

The TS queued the open deliveries and the RPC answers on a mocked service client. Here the open deliveries are real
peppol_deliveries rows, and the two lifecycle RPCs (record_peppol_delivery_event, record_peppol_delivery_evidence; the
peppol module's) are recorded by spies that answer as the RPCs did, so what the poll hands them is what is checked.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.common.logger import create_test_logger
from api.invoices.peppol_delivery_sync import poll_open_peppol_deliveries
from api.invoices.peppol_transport import PeppolDeliveryEvidence, PeppolTransportError, PeppolVerifiedEvent
from api.models.user import User
from api.peppol import service as peppol_service
from api.tests.invoicing.peppol_rows import insert_delivery
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def event(status: str, terminal: bool = False, submission: str = "int-1") -> PeppolVerifiedEvent:
  return PeppolVerifiedEvent(
    provider="qvalia",
    provider_tenant_id="SE5595386219",
    provider_submission_id=submission,
    provider_event_id=f"document_delivery:{submission}:{status}",
    idempotency_key=None,
    event_code="status_poll",
    normalized_status=status,  # type: ignore[arg-type]
    is_terminal=terminal,
    detail=status,
    occurred_at="2026-08-21T11:00:00.000Z",
    raw_payload={},
    event_sha256="b" * 64,
    verification_method="provider_poll",
  )


EVIDENCE = PeppolDeliveryEvidence(
  provider="qvalia",
  evidence_type="qvalia_message_record",
  payload={},
  exact_document=None,
  exact_document_sha256=None,
  evidence_sha256="c" * 64,
  retrieved_at="2026-08-21T11:00:01.000Z",
)


class Transport:
  provider = "qvalia"
  tenant_id = "SE5595386219"

  def __init__(self, answers: list[Any] | None = None, *, polls: bool = True) -> None:
    self.answers = answers if answers is not None else [[event("transport_succeeded")]]
    self.asked: list[str] = []
    self.evidence_asked: list[str] = []
    if not polls:
      self.poll_delivery_status = None  # type: ignore[assignment]

  async def poll_delivery_status(self, provider_submission_id: str) -> list[PeppolVerifiedEvent]:
    self.asked.append(provider_submission_id)
    answer = self.answers[min(len(self.asked) - 1, len(self.answers) - 1)]
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def retrieve_evidence(self, provider_submission_id: str) -> list[PeppolDeliveryEvidence]:
    self.evidence_asked.append(provider_submission_id)
    return [EVIDENCE]


class Rpcs:
  """The lifecycle RPCs, recorded: the event RPC answers the delivery moved to the event's status."""

  def __init__(self) -> None:
    self.events: list[dict[str, Any]] = []
    self.evidence: list[dict[str, Any]] = []

  async def record_event(self, session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    self.events.append(kwargs)
    return {"status": kwargs["normalized_status"], "status_at": kwargs["occurred_at"]}

  async def record_evidence(self, session: AsyncSession, **kwargs: Any) -> str:
    self.evidence.append(kwargs)
    return "evidence-1"


@pytest.fixture
def rpcs(monkeypatch: pytest.MonkeyPatch) -> Rpcs:
  spies = Rpcs()
  monkeypatch.setattr(peppol_service, "record_peppol_delivery_event", spies.record_event)
  monkeypatch.setattr(peppol_service, "record_peppol_delivery_evidence", spies.record_evidence)
  return spies


def log() -> Any:
  return create_test_logger("test", [])


class TestPollOpenPeppolDeliveries:
  async def test_records_the_provider_status_through_the_lifecycle_rpc_with_the_delivery_identity_and_fetches_evidence(
    self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs
  ) -> None:
    delivery = await insert_delivery(session, company, user.id, provider_submission_id="int-1")
    transport = Transport()

    result = await poll_open_peppol_deliveries(session, transport, log())  # type: ignore[arg-type]

    assert (result.polled, result.advanced, result.unchanged, result.failed, result.deferred) == (1, 1, 0, 0, 0)
    assert len(rpcs.events) == 1
    assert (
      rpcs.events[0].items()
      >= {
        "company_id": str(company),
        "idempotency_key": str(delivery["idempotency_key"]),
        "provider_tenant_id": "SE5595386219",
        "provider_submission_id": "int-1",
        "provider_event_id": "document_delivery:int-1:transport_succeeded",
        "normalized_status": "transport_succeeded",
        "verification_method": "provider_poll",
      }.items()
    )
    assert transport.evidence_asked == ["int-1"]
    assert len(rpcs.evidence) == 1
    assert (rpcs.evidence[0]["company_id"], rpcs.evidence[0]["evidence_type"]) == (str(company), "qvalia_message_record")

  async def test_counts_a_delivery_the_provider_has_nothing_new_about_as_unchanged(self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs) -> None:
    await insert_delivery(session, company, user.id)
    result = await poll_open_peppol_deliveries(session, Transport([[]]), log())  # type: ignore[arg-type]
    assert (result.polled, result.advanced, result.unchanged) == (1, 0, 1)
    assert rpcs.events == []

  async def test_isolates_a_failing_poll_and_keeps_the_pass_going(self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs) -> None:
    earlier = datetime.now(UTC) - timedelta(minutes=5)
    await insert_delivery(session, company, user.id, provider_submission_id="int-1", status_at=earlier)
    await insert_delivery(session, company, user.id, provider_submission_id="int-2")
    transport = Transport([RuntimeError("Qvalia answered 503"), []])
    result = await poll_open_peppol_deliveries(session, transport, log())  # type: ignore[arg-type]
    assert (result.polled, result.failed, result.unchanged) == (2, 1, 1)
    assert result.errors == [{"providerSubmissionId": "int-1", "reason": "Qvalia answered 503"}]

  async def test_asks_only_about_deliveries_the_access_point_may_still_move_submitting_and_submission_accepted(
    self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs
  ) -> None:
    # transport_succeeded is final for our purposes: Qvalia's status carries no business responses.
    await insert_delivery(session, company, user.id, provider_submission_id="submitting", status="submitting")
    await insert_delivery(session, company, user.id, provider_submission_id="accepted", status="submission_accepted")
    await insert_delivery(session, company, user.id, provider_submission_id="delivered", status="transport_succeeded")
    await insert_delivery(session, company, user.id, provider_submission_id="failed", status="failed", terminal_at=datetime.now(UTC))
    await insert_delivery(session, company, user.id, provider_submission_id="other-provider", provider="storecove")
    transport = Transport([[]])
    await poll_open_peppol_deliveries(session, transport, log())  # type: ignore[arg-type]
    assert sorted(transport.asked) == ["accepted", "submitting"]

  @pytest.mark.parametrize(("label", "code"), [("the connector service budget", "CONNECTOR_RATE_LIMITED"), ("a bare 429", "HTTP_429")])
  async def test_stops_the_pass_at_the_budget_and_defers_the_rest_to_the_next_run(
    self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs, label: str, code: str
  ) -> None:
    base = datetime.now(UTC) - timedelta(minutes=10)
    for i in range(1, 5):
      await insert_delivery(session, company, user.id, provider_submission_id=f"int-{i}", status_at=base + timedelta(minutes=i))
    transport = Transport([[], PeppolTransportError("Connector: busy", retryable=True, code=code), [event("transport_succeeded")]])

    result = await poll_open_peppol_deliveries(session, transport, log())  # type: ignore[arg-type]

    assert (result.polled, result.advanced, result.unchanged, result.failed, result.deferred, result.errors) == (1, 0, 1, 0, 3, [])
    assert transport.asked == ["int-1", "int-2"]
    assert rpcs.events == []

  async def test_keeps_the_pass_going_after_a_transport_failure_that_is_not_the_budget(
    self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs
  ) -> None:
    earlier = datetime.now(UTC) - timedelta(minutes=5)
    await insert_delivery(session, company, user.id, provider_submission_id="int-1", status_at=earlier)
    await insert_delivery(session, company, user.id, provider_submission_id="int-2")
    transport = Transport([PeppolTransportError("Connector: upstream", retryable=False, code="CONNECTOR_UPSTREAM_SHAPE"), []])
    result = await poll_open_peppol_deliveries(session, transport, log())  # type: ignore[arg-type]
    assert (result.polled, result.failed, result.unchanged, result.deferred) == (2, 1, 1, 0)
    assert result.errors == [{"providerSubmissionId": "int-1", "reason": "Connector: upstream"}]

  async def test_is_a_no_op_for_a_transport_without_polling(self, session: AsyncSession, company: UUID, user: User, rpcs: Rpcs) -> None:
    await insert_delivery(session, company, user.id)
    result = await poll_open_peppol_deliveries(session, Transport(polls=False), log())  # type: ignore[arg-type]
    assert result.polled == 0
    assert rpcs.events == []
