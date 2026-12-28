"""Port of src/lib/invoices/distribution/__tests__/adapters.test.ts (7 cases, invoicing.api.23). The contract's schemas and seeded
walks of the fake against Node: tests/parity/invoicing/test_parity_delivery_adapters.py."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter, FakeCollectionsStore
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsCallContext
from api.invoices.distribution_adapters import delivery_adapter_for
from api.invoices.distribution_adapters.connector import DELIVERY_SEND_TIMEOUT_MS, ConnectorDeliveryAdapter, ConnectorDeliveryAdapterDeps, delivery_timeout_ms
from api.invoices.distribution_adapters.fake import FakeDeliveryAdapter, decode_fake_delivery_ref
from api.invoices.distribution_port import register_delivery_adapter, reset_delivery_adapters_for_tests, resolve_delivery_adapter
from api.mcp import service as connect
from api.mcp.connect_delivery_contract import DELIVERY_OPERATIONS, DeliveryOperation, safe_parse_delivery
from api.settings import settings
from api.tests.banking.connect_fakes import Fetch
from api.tests.invoicing.collections_fakes import DELIVERY_FIXTURES, fake_connector

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/delivery", "key": "gnubok_ck_test"}
CTX = CollectionsCallContext("company-1", "handle-1")
SENT = datetime(2026, 10, 4, 8, tzinfo=UTC)
SEND = DELIVERY_FIXTURES["send"]["request"]


def connector(fetch: Any) -> ConnectorDeliveryAdapter:
  return ConnectorDeliveryAdapter(UPSTREAM, ConnectorDeliveryAdapterDeps(fetch=fetch))


@pytest.mark.asyncio
class TestConnectDeliveryAdapter:
  @pytest.fixture(autouse=True)
  def _connector(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_connector(monkeypatch)

  @pytest.mark.parametrize("operation", list(DELIVERY_OPERATIONS))
  async def test_method_path_headers_and_the_parsed_answer(self, operation: DeliveryOperation) -> None:
    definition, fixture = DELIVERY_OPERATIONS[operation], DELIVERY_FIXTURES[operation]
    fetch = Fetch(200, fixture["response"])
    result = await getattr(connector(fetch), operation)(CTX, fixture["request"])
    assert result == safe_parse_delivery(operation, "response", fixture["response"]).data
    [(url, init)] = fetch.calls
    assert (url, init["method"]) == (f"{UPSTREAM['baseUrl']}{definition['path']}", definition["method"])
    expected = {
      "Authorization": "Bearer gnubok_ck_test",
      "X-Connect-Contract-Version": connect.CONTRACT_VERSION,
      "X-Connector-Company": "company-1",
      "X-Connector-Connection": "handle-1",
    }
    assert {name: init["headers"].get(name) for name in expected} == expected

  async def test_waits_longer_than_connect_for_a_send_and_maps_refusals_to_collections_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (delivery_timeout_ms("send"), delivery_timeout_ms("status")) == (DELIVERY_SEND_TIMEOUT_MS, 30_000)
    assert DELIVERY_SEND_TIMEOUT_MS > 120_000
    fetch = Fetch(422, {"error": "x", "code": "CONNECTOR_DELIVERY_METHOD_UNAVAILABLE"})
    with pytest.raises(CollectionsError) as refused:
      await connector(fetch).send(CTX, SEND)
    assert (refused.value.code, refused.value.retryable) == ("CONNECTOR_DELIVERY_METHOD_UNAVAILABLE", False)

    waited: dict[str, float] = {}

    async def record(*, operation: str, timeout_ms: float, **_: Any) -> None:
      waited[operation] = timeout_ms

    monkeypatch.setattr(connect, "call_connector_operation", record)
    for name, fixture in DELIVERY_FIXTURES.items():
      await getattr(ConnectorDeliveryAdapter(UPSTREAM), name)(CTX, fixture["request"])
    assert waited == {"delivery.methods": 30_000, "delivery.send": DELIVERY_SEND_TIMEOUT_MS, "delivery.status": 30_000}


class Fake:
  def __init__(self) -> None:
    self.now = SENT
    self.adapter = FakeDeliveryAdapter(now=lambda: self.now, minute_ms=60_000, sent={})


@pytest.mark.asyncio
class TestFakeDeliveryAdapter:
  async def test_finds_a_debtor_reachable_unless_its_identifier_ends_in_0(self) -> None:
    async def lookup(request: dict[str, Any]) -> tuple[Any, ...]:
      answer = await Fake().adapter.methods(CTX, request)
      return answer["method"], answer["reachable"], answer["reasonCode"]

    def business(org_number: str) -> dict[str, Any]:
      return {"method": "einvoice_bank", "debtor": {"kind": "business", "orgNumber": org_number, "personalNumber": None}}

    assert await lookup(DELIVERY_FIXTURES["methods"]["request"]) == ("kivra", True, None)
    assert await lookup(business("5561234560")) == ("einvoice_bank", False, "not_registered")
    assert await lookup(business("5561234567")) == ("einvoice_bank", True, None)

  async def test_sends_replays_the_same_handle_and_walks_scheduled_sent_delivered(self) -> None:
    fake = Fake()
    receipt = await fake.adapter.send(CTX, SEND)
    ref = receipt["deliveryRef"]
    assert receipt["case"] is None
    assert decode_fake_delivery_ref(ref) == ("kivra", int(SENT.timestamp() * 1000))
    fake.now += timedelta(seconds=30)
    assert (await fake.adapter.send(CTX, SEND))["deliveryRef"] == ref

    async def states() -> list[str]:
      answer = await fake.adapter.status(CTX, {"deliveryRef": ref})
      assert safe_parse_delivery("status", "response", answer).success
      return [status["state"] for status in answer]

    assert await states() == ["scheduled"]
    fake.now = SENT + timedelta(minutes=1)
    assert await states() == ["scheduled", "sent"]
    fake.now = SENT + timedelta(minutes=3)
    assert await states() == ["scheduled", "sent", "delivered"]

  async def test_answers_a_watching_case_when_follow_up_is_asked_for_which_the_collections_fake_can_start(self) -> None:
    follow_up = {"caseIdempotencyKey": "case-9", "reminderFeeAgreed": False}
    receipt = await Fake().adapter.send(CTX, {**SEND, "idempotencyKey": "delivery-2", "followUp": follow_up})
    case = receipt["case"]
    assert (case["stage"], case["actions"], case["isOpen"]) == ("invoice_sent", ["start", "withdraw"], True)
    collections = FakeCollectionsAdapter(now=lambda: SENT + timedelta(minutes=1), store=FakeCollectionsStore())
    start = {"idempotencyKey": "start-1", "caseRef": case["caseRef"], "action": "start", "step": "reminder", "message": None, "until": None}
    assert (await collections.case_action(CTX, start))["stage"] == "reminder"

  async def test_refuses_an_unknown_delivery_handle(self) -> None:
    with pytest.raises(CollectionsError) as refused:
      await Fake().adapter.status(CTX, {"deliveryRef": "nope"})
    assert refused.value.code == "COLLECTIONS_NOT_FOUND"


class TestDeliveryRegistry:
  @pytest.fixture(autouse=True)
  def _fresh_registry(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    reset_delivery_adapters_for_tests()
    monkeypatch.setattr(settings, "CONNECTOR_KEY", "")
    yield
    reset_delivery_adapters_for_tests()

  def test_resolves_by_route_the_fake_always_connect_only_with_a_key_never_a_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_delivery_adapter("fake") is None
    assert isinstance(delivery_adapter_for("fake"), FakeDeliveryAdapter)
    assert delivery_adapter_for("connect") is None
    reset_delivery_adapters_for_tests()
    monkeypatch.setattr(settings, "CONNECTOR_KEY", "gnubok_ck_x")
    assert connect.delivery_connector_mode() == {"baseUrl": "https://connect.accounted.se/api/connect/delivery", "key": "gnubok_ck_x"}
    assert isinstance(delivery_adapter_for("connect"), ConnectorDeliveryAdapter)

  def test_keeps_an_adapter_registered_earlier(self, monkeypatch: pytest.MonkeyPatch) -> None:
    class Double(FakeDeliveryAdapter):
      route = "connect"

    double = Double()
    register_delivery_adapter(double)
    monkeypatch.setattr(settings, "CONNECTOR_KEY", "gnubok_ck_x")
    assert delivery_adapter_for("connect") is double
