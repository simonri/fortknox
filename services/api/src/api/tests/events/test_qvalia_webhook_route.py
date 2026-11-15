"""Port of src/app/api/webhooks/peppol/qvalia/__tests__/route.test.ts: POST /webhooks/peppol/qvalia.

The TS ran the real Qvalia transport (its webhook verification and status mapping) with the Supabase client and fetch
mocked. The transport and the delivery-record writers are invoicing's (stubs until invoicing.api.09/.13 land). The
route's own decisions (503 unconfigured, 401 on an auth refusal, 400 on any other refusal, unknown submissions, 500
only when nothing was recorded, best-effort evidence) are tested here against a transport double; the cases that pin
the transport's own verification and mapping run against the real transport and wait for it (needs_stub).
"""

import json
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import service as invoices_service
from api.webhooks import endpoints

IDEMPOTENCY_KEY = "33333333-3333-4333-8333-333333333333"
COMPANY = UUID("11111111-1111-4111-8111-111111111111")

DELIVERED = {
  "eventType": "document_delivery",
  "accountRegNo": "SE5560000000",
  "documentType": "Invoice",
  "direction": "outgoing",
  "integrationId": "int-1",
  "occurredAt": "2026-08-19T09:26:10.104Z",
  "globalTransactionId": "int-1",
  "status": {"status": "processed", "event": "message-log/update", "deliveryMethod": "peppol", "updatedAt": "2026-08-19T09:26:09.881Z"},
  "peppol_metadata": {"messageId": "abc@QVALIA-PSE000094", "accessPoint": "PSE000094"},
}


@dataclass
class Config:
  webhook_secret: str | None = "shared-secret-1234567890"
  webhook_signing_secret: str | None = None


@dataclass
class Event:
  provider_submission_id: str | None = "int-1"
  event_code: str = "document_delivery:int-1:processed"
  normalized_status: str = "transport_succeeded"


@dataclass
class Transport:
  events: list[Event] = field(default_factory=lambda: [Event()])
  refusal: Exception | None = None
  evidence: list[Any] | Exception = field(default_factory=lambda: [{"evidence_type": "qvalia_message_record", "document_payload": "<Invoice/>"}])
  verified: list[tuple[Any, bytes]] = field(default_factory=list)

  async def verify_webhook(self, *, headers: Any, raw_body: bytes) -> list[Event]:
    self.verified.append((headers, raw_body))
    if self.refusal:
      raise self.refusal
    return self.events

  async def retrieve_evidence(self, submission_id: str) -> list[Any]:
    if isinstance(self.evidence, Exception):
      raise self.evidence
    return self.evidence


@dataclass
class World:
  config: Config | None = field(default_factory=Config)
  transport: Transport = field(default_factory=Transport)
  delivery: Any = field(default_factory=lambda: type("Row", (), {"company_id": COMPANY, "idempotency_key": IDEMPOTENCY_KEY})())
  lookups: list[str] = field(default_factory=list)
  events: list[dict[str, Any]] = field(default_factory=list)
  evidence: list[dict[str, Any]] = field(default_factory=list)
  persist_error: Exception | None = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World()

  async def find(session: Any, provider: str, submission_id: str) -> Any:
    assert provider == "qvalia"
    w.lookups.append(submission_id)
    return w.delivery

  async def persist_event(session: Any, *, company_id: UUID, event: Any, idempotency_key: str) -> None:
    if w.persist_error:
      raise w.persist_error
    w.events.append({"company_id": company_id, "event": event, "idempotency_key": idempotency_key})

  async def persist_evidence(session: Any, *, company_id: UUID, idempotency_key: str, evidence: Any) -> None:
    w.evidence.append({"company_id": company_id, "idempotency_key": idempotency_key, "evidence": evidence})

  monkeypatch.setattr(invoices_service, "read_qvalia_config_from_env", lambda env=None: w.config)
  monkeypatch.setattr(invoices_service, "create_qvalia_transport", lambda config: w.transport)
  monkeypatch.setattr(invoices_service, "persist_verified_peppol_event", persist_event)
  monkeypatch.setattr(invoices_service, "persist_peppol_evidence", persist_evidence)
  monkeypatch.setattr(endpoints, "find_peppol_delivery", find)
  return w


async def post(client: httpx.AsyncClient, body: Any = DELIVERED, headers: dict[str, str] | None = None) -> httpx.Response:
  content = body if isinstance(body, str) else json.dumps(body)
  return await client.post("/webhooks/peppol/qvalia", content=content, headers={"content-type": "application/json", **(headers or {})})


class TestQvaliaWebhook:
  @pytest.mark.asyncio
  async def test_answers_503_when_the_webhook_secret_is_not_configured(self, client: httpx.AsyncClient, world: World) -> None:
    world.config = Config(webhook_secret=None)
    response = await post(client)
    assert response.status_code == 503 and response.json() == {"error": "webhook_not_configured"}
    world.config = None
    assert (await post(client)).status_code == 503
    assert world.events == []

  @pytest.mark.asyncio
  async def test_answers_401_for_a_refused_authentication_and_records_nothing(self, client: httpx.AsyncClient, world: World) -> None:
    world.transport.refusal = invoices_service.QvaliaApiError("auth", "Missing or invalid webhook secret")
    response = await post(client)
    assert response.status_code == 401 and response.json() == {"error": "unauthorized"}
    assert world.events == [] and world.lookups == []

  @pytest.mark.asyncio
  async def test_answers_400_for_a_body_the_transport_refuses(self, client: httpx.AsyncClient, world: World) -> None:
    world.transport.refusal = ValueError("Webhook body is not JSON")
    response = await post(client, "not json")
    assert response.status_code == 400 and response.json() == {"error": "invalid_payload"}
    assert world.events == []
    # The transport verified the raw bytes exactly as sent.
    assert world.transport.verified[0][1] == b"not json"

  @pytest.mark.asyncio
  async def test_resolves_the_delivery_records_the_verified_event_and_stores_evidence(self, client: httpx.AsyncClient, world: World) -> None:
    response = await post(client)
    assert response.status_code == 200
    assert response.json() == {"received": True, "recorded": 1, "unmatched": 0, "failed": 0}
    assert world.lookups == ["int-1"]
    [recorded] = world.events
    assert (recorded["company_id"], recorded["idempotency_key"], recorded["event"].provider_submission_id) == (COMPANY, IDEMPOTENCY_KEY, "int-1")
    [evidence] = world.evidence
    assert (evidence["company_id"], evidence["evidence"]["document_payload"]) == (COMPANY, "<Invoice/>")

  @pytest.mark.asyncio
  async def test_acknowledges_events_for_unknown_submissions_with_200(self, client: httpx.AsyncClient, world: World) -> None:
    world.delivery = None
    response = await post(client)
    assert response.status_code == 200
    assert response.json() == {"received": True, "recorded": 0, "unmatched": 1, "failed": 0}
    assert world.events == []

  @pytest.mark.asyncio
  async def test_counts_an_event_without_a_submission_id_as_unmatched_without_a_lookup(self, client: httpx.AsyncClient, world: World) -> None:
    world.transport.events = [Event(provider_submission_id=None)]
    response = await post(client)
    assert response.json() == {"received": True, "recorded": 0, "unmatched": 1, "failed": 0}
    assert world.lookups == []

  @pytest.mark.asyncio
  async def test_ignores_events_the_transport_does_not_report_and_never_touches_the_database(self, client: httpx.AsyncClient, world: World) -> None:
    # Inbound-direction events: the transport reports none for them.
    world.transport.events = []
    response = await post(client, {**DELIVERED, "direction": "incoming", "eventType": "new_document"})
    assert response.json() == {"received": True, "recorded": 0, "unmatched": 0, "failed": 0}
    assert world.lookups == []

  @pytest.mark.asyncio
  async def test_answers_500_when_our_own_persistence_fails(self, client: httpx.AsyncClient, world: World) -> None:
    world.persist_error = RuntimeError("db down")
    response = await post(client)
    assert response.status_code == 500
    assert response.json() == {"received": True, "recorded": 0, "unmatched": 0, "failed": 1}

  @pytest.mark.asyncio
  async def test_keeps_the_verified_event_when_evidence_retrieval_fails(self, client: httpx.AsyncClient, world: World) -> None:
    world.transport.evidence = OSError("fetch failed")
    response = await post(client)
    assert response.status_code == 200
    assert response.json() == {"received": True, "recorded": 1, "unmatched": 0, "failed": 0}
    assert world.evidence == []

  @pytest.mark.asyncio
  async def test_fetches_no_evidence_for_a_status_without_a_message_record(self, client: httpx.AsyncClient, world: World) -> None:
    world.transport.events = [Event(normalized_status="submitted")]
    assert (await post(client)).json()["recorded"] == 1
    assert world.evidence == []

  @pytest.mark.asyncio
  async def test_answers_503_when_neither_the_signing_secret_nor_the_shared_secret_is_configured(self, client: httpx.AsyncClient, world: World) -> None:
    world.config = Config(webhook_secret=None, webhook_signing_secret=None)
    assert (await post(client)).status_code == 503


# ── The transport's own verification (invoicing.api.13's Qvalia transport) ───────────────────────────────────────

STUB = "api.invoices.service.create_qvalia_transport"
SIGNING_SECRET = "qv_whsec_route_test"
T = 1790000000
DELIVERED_V1 = "d8d11ce5f2c9f3f295a1aa3a8af825e77daccc7440de2d96a96c19ec92799966"


SHARED_SECRET = "shared-secret-1234567890"
ENV = {"QVALIA_API_KEY": "k", "QVALIA_PARTNER_REG_NO": "SE5560000000", "QVALIA_BASE_URL": "https://api-qa.qvalia.com", "QVALIA_WEBHOOK_SECRET": SHARED_SECRET}


@pytest.fixture
def real_transport(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The real Qvalia transport (no create_qvalia_transport double), its config read from the TS's environment, the
  route's lookup and persisters still recorded by `world`, and the clock at T."""
  from api.webhooks import signing

  state: dict[str, Any] = {"env": dict(ENV), "now": T}
  # Drop the transport double and the config double of `world`; keep its recorders below.
  monkeypatch.undo()
  config_reader = invoices_service.read_qvalia_config_from_env
  monkeypatch.setattr(endpoints, "find_peppol_delivery", _world_find(world))
  monkeypatch.setattr(invoices_service, "persist_verified_peppol_event", _world_persist(world))
  monkeypatch.setattr(invoices_service, "persist_peppol_evidence", _world_evidence(world))
  monkeypatch.setattr(invoices_service, "read_qvalia_config_from_env", lambda env=None: config_reader(state["env"]))
  monkeypatch.setattr(signing, "_now_seconds", lambda: state["now"])
  return state


def _world_find(world: World) -> Any:
  async def find(session: Any, provider: str, submission_id: str) -> Any:
    world.lookups.append(submission_id)
    return world.delivery

  return find


def _world_persist(world: World) -> Any:
  async def persist(session: Any, *, company_id: UUID, event: Any, idempotency_key: str) -> None:
    world.events.append({"company_id": company_id, "event": event, "idempotency_key": idempotency_key})

  return persist


def _world_evidence(world: World) -> Any:
  async def persist(session: Any, *, company_id: UUID, idempotency_key: str, evidence: Any) -> None:
    world.evidence.append(evidence)

  return persist


def signed(signature: str | None, **extra: str) -> dict[str, str]:
  headers = {"X-Qvalia-Event-Id": "evt_route_test", **extra}
  if signature:
    headers["X-Qvalia-Signature"] = signature
  return headers


@pytest.mark.needs_stub(STUB)
class TestQvaliaSharedSecret:
  @pytest.mark.asyncio
  async def test_answers_401_for_a_missing_or_wrong_shared_secret_and_records_nothing(
    self, client: httpx.AsyncClient, world: World, real_transport: dict[str, Any]
  ) -> None:
    assert (await post(client)).status_code == 401
    assert (await post(client, headers={"X-Accounted-Webhook-Key": "wrong"})).status_code == 401
    assert world.events == []

  @pytest.mark.asyncio
  async def test_records_the_verified_event_as_shared_secret_header(self, client: httpx.AsyncClient, world: World, real_transport: dict[str, Any]) -> None:
    response = await post(client, headers={"X-Accounted-Webhook-Key": SHARED_SECRET})
    assert response.json() == {"received": True, "recorded": 1, "unmatched": 0, "failed": 0}
    event = world.events[0]["event"]
    assert (event.provider_submission_id, event.normalized_status) == ("int-1", "transport_succeeded")


@pytest.mark.needs_stub(STUB)
class TestQvaliaSignedWebhooks:
  """QVALIA_WEBHOOK_SIGNING_SECRET set. The vector is HMAC-SHA256(SIGNING_SECRET, f"{T}." + json.dumps(DELIVERED) as
  JSON.stringify writes it), cross-checked with openssl in the TS."""

  @pytest.fixture(autouse=True)
  def _signing(self, real_transport: dict[str, Any]) -> None:
    real_transport["env"]["QVALIA_WEBHOOK_SIGNING_SECRET"] = SIGNING_SECRET

  @staticmethod
  def body(value: Any = DELIVERED) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)

  @pytest.mark.asyncio
  async def test_records_an_event_whose_signature_verifies_over_the_raw_body(self, client: httpx.AsyncClient, world: World) -> None:
    response = await post(client, self.body(), headers=signed(f"t={T},v1={DELIVERED_V1}"))
    assert response.status_code == 200 and response.json()["recorded"] == 1
    assert world.events[0]["event"].verification_method == "hmac_sha256_signature"

  @pytest.mark.asyncio
  async def test_answers_503_when_neither_secret_is_configured(self, client: httpx.AsyncClient, real_transport: dict[str, Any]) -> None:
    del real_transport["env"]["QVALIA_WEBHOOK_SIGNING_SECRET"]
    del real_transport["env"]["QVALIA_WEBHOOK_SECRET"]
    assert (await post(client, self.body(), headers=signed(f"t={T},v1={DELIVERED_V1}"))).status_code == 503

  @pytest.mark.asyncio
  async def test_requires_the_signature_once_the_signing_secret_is_set(self, client: httpx.AsyncClient, world: World) -> None:
    response = await post(client, self.body(), headers=signed(None, **{"X-Accounted-Webhook-Key": SHARED_SECRET}))
    assert response.status_code == 401 and world.events == [] and world.lookups == []

  @pytest.mark.asyncio
  async def test_refuses_a_body_changed_after_signing(self, client: httpx.AsyncClient, world: World) -> None:
    tampered = self.body({**DELIVERED, "status": {**DELIVERED["status"], "status": "rejected"}})  # type: ignore[dict-item]
    assert (await post(client, tampered, headers=signed(f"t={T},v1={DELIVERED_V1}"))).status_code == 401
    assert world.events == []

  @pytest.mark.asyncio
  async def test_refuses_a_timestamp_changed_without_re_signing(self, client: httpx.AsyncClient, world: World, real_transport: dict[str, Any]) -> None:
    real_transport["now"] = T + 60
    assert (await post(client, self.body(), headers=signed(f"t={T + 60},v1={DELIVERED_V1}"))).status_code == 401
    assert world.events == []

  @pytest.mark.asyncio
  async def test_refuses_an_authentic_delivery_replayed_after_the_5_minute_window(self, client: httpx.AsyncClient, real_transport: dict[str, Any]) -> None:
    real_transport["now"] = T + 301
    assert (await post(client, self.body(), headers=signed(f"t={T},v1={DELIVERED_V1}"))).status_code == 401
    real_transport["now"] = T + 299
    assert (await post(client, self.body(), headers=signed(f"t={T},v1={DELIVERED_V1}"))).status_code == 200

  @pytest.mark.asyncio
  async def test_refuses_a_signature_made_with_another_secret(self, client: httpx.AsyncClient, real_transport: dict[str, Any]) -> None:
    real_transport["env"]["QVALIA_WEBHOOK_SIGNING_SECRET"] = "a-different-secret"
    assert (await post(client, self.body(), headers=signed(f"t={T},v1={DELIVERED_V1}"))).status_code == 401
