"""src/lib/collections/__tests__/connector-adapter.test.ts (invoicing.api.15) and the registration of adapters/index.ts."""

from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import collections_adapters
from api.invoices.collections_adapters.connector import (
  COLLECTIONS_DEFAULT_TIMEOUT_MS,
  COLLECTIONS_LONG_TIMEOUT_MS,
  ConnectorCollectionsAdapter,
  ConnectorCollectionsAdapterDeps,
  collections_timeout_ms,
)
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsCallContext
from api.invoices.collections_registry import (
  choose_collections_route,
  register_collections_adapter,
  reset_collections_adapters_for_tests,
  resolve_collections_adapter,
)
from api.mcp import service as connect
from api.mcp.connect_collections_contract import COLLECTIONS_OPERATIONS, CollectionsOperation, safe_parse_collections
from api.tests.banking.connect_fakes import Fetch
from api.tests.invoicing.collections_fakes import CONNECT_FIXTURES, fake_connector

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/collections", "key": "gnubok_ck_test"}
CTX = CollectionsCallContext("company-1", "handle-1")
Adapter = ConnectorCollectionsAdapter

CALLS: dict[CollectionsOperation, Callable[[Adapter, Any], Awaitable[Any]]] = {
  "connection": lambda a, _: a.connection(CTX),
  "onboard": lambda a, r: a.onboard(CTX, r),
  "cancelOnboarding": lambda a, r: a.cancel_onboarding(CTX, r),
  "acceptTerms": lambda a, r: a.accept_terms(CTX, r),
  "startSignature": lambda a, r: a.start_signature(CTX, r),
  "updateSettings": lambda a, r: a.update_settings(CTX, r),
  "disconnect": lambda a, r: a.disconnect(CTX, r),
  "openCase": lambda a, r: a.open_case(CTX, r),
  "getCase": lambda a, r: a.get_case(CTX, r),
  "caseAction": lambda a, r: a.case_action(CTX, r),
  "caseDocument": lambda a, r: a.case_document(CTX, r),
  "registerPayment": lambda a, r: a.register_payment(CTX, r),
  "revertPayment": lambda a, r: a.revert_payment(CTX, r),
  "registerCreditNote": lambda a, r: a.register_credit_note(CTX, r),
  "changes": lambda a, r: a.changes(r),
  "settlements": lambda a, r: a.settlements(CTX, r),
  "settlement": lambda a, r: a.settlement(CTX, r),
  "settlementDocument": lambda a, r: a.settlement_document(CTX, r),
  "settlementBooked": lambda a, r: a.mark_settlement_booked(CTX, r),
}


@pytest.fixture(autouse=True)
def _connector(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_connector(monkeypatch)


def build(fetch: Any, **upstream: str) -> Adapter:
  return ConnectorCollectionsAdapter({**UPSTREAM, **upstream}, ConnectorCollectionsAdapterDeps(fetch=fetch))


async def refusal(awaitable: Awaitable[Any]) -> CollectionsError:
  with pytest.raises(CollectionsError) as caught:
    await awaitable
  return caught.value


@pytest.mark.asyncio
class TestConnectCollectionsAdapter:
  async def test_is_the_connect_route(self) -> None:
    assert ConnectorCollectionsAdapter(UPSTREAM).route == "connect"

  @pytest.mark.parametrize("operation", list(COLLECTIONS_OPERATIONS))
  async def test_right_method_and_path_contract_headers_the_fixture_answer_parsed(self, operation: CollectionsOperation) -> None:
    definition, fixture = COLLECTIONS_OPERATIONS[operation], CONNECT_FIXTURES[operation]
    fetch = Fetch(200, fixture["response"])

    result = await CALLS[operation](build(fetch), fixture["request"])

    assert result == safe_parse_collections(operation, "response", fixture["response"]).data
    [(url, init)] = fetch.calls
    headers = init["headers"]
    assert url == f"{UPSTREAM['baseUrl']}{definition['path']}"
    assert init["method"] == definition["method"]
    assert headers[connect.CONTRACT_VERSION_HEADER] == connect.CONTRACT_VERSION
    assert headers["Authorization"] == "Bearer gnubok_ck_test"
    # Every company operation names the company and the connection; the key-wide feed names neither.
    if definition["company"]:
      assert headers["X-Connector-Company"] == "company-1"
      assert headers["X-Connector-Connection"] == "handle-1"
    else:
      assert "X-Connector-Company" not in headers
    assert fetch.sent == safe_parse_collections(operation, "request", fixture["request"]).data

  async def test_sends_no_connection_header_before_onboarding(self) -> None:
    fetch = Fetch(200, CONNECT_FIXTURES["connection"]["response"])
    await build(fetch).connection(CollectionsCallContext("company-1", None))
    assert "X-Connector-Connection" not in fetch.calls[0][1]["headers"]

  async def test_waits_longer_than_connect_for_the_resumable_writes_and_30_s_for_the_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
    waited: dict[str, float] = {}

    async def record(*, operation: str, timeout_ms: float, **_: Any) -> None:
      waited[operation.removeprefix("collections.")] = timeout_ms

    monkeypatch.setattr(connect, "call_connector_operation", record)
    for call in CALLS.values():
      await call(ConnectorCollectionsAdapter(UPSTREAM), {})
    assert COLLECTIONS_LONG_TIMEOUT_MS > 120_000
    assert waited == {op: COLLECTIONS_LONG_TIMEOUT_MS if op in ("onboard", "openCase") else COLLECTIONS_DEFAULT_TIMEOUT_MS for op in CALLS}
    assert collections_timeout_ms("registerPayment") == COLLECTIONS_DEFAULT_TIMEOUT_MS == 30_000

  async def test_raises_collections_error_with_the_envelope_code_on_a_refusal(self) -> None:
    fetch = Fetch(422, {"error": "debtor", "code": "CONNECTOR_COLLECTIONS_DEBTOR_INVALID", "retryable": False, "detail": "address.postalCode"})
    error = await refusal(build(fetch).open_case(CTX, CONNECT_FIXTURES["openCase"]["request"]))
    assert (error.code, error.retryable, error.detail, error.status) == (
      "CONNECTOR_COLLECTIONS_DEBTOR_INVALID",
      False,
      "address.postalCode",
      422,
    )

  async def test_a_protocol_error_on_an_answer_that_breaks_the_contract_and_unreachable_on_a_network_failure(self) -> None:
    protocol = await refusal(build(Fetch(200, {"state": "weird"})).connection(CTX))
    assert (protocol.code, protocol.retryable) == ("CONNECTOR_PROTOCOL_ERROR", False)

    async def down(url: str, init: dict[str, Any]) -> Any:
      raise ConnectionError("fetch failed")

    unreachable = await refusal(build(down).get_case(CTX, {"caseRef": "c-1"}))
    assert (unreachable.code, unreachable.retryable) == ("CONNECTOR_UNREACHABLE", True)

  @pytest.mark.parametrize("amount", [0.1 + 0.2, Decimal("0.301")])
  async def test_never_sends_a_request_that_breaks_the_contract(self, amount: Any) -> None:
    fetch = Fetch(200, {})
    request = CONNECT_FIXTURES["openCase"]["request"]
    error = await refusal(build(fetch).open_case(CTX, {**request, "invoice": {**request["invoice"], "claimAmount": amount}}))
    assert error.code == "CONNECTOR_REQUEST_INVALID"
    assert fetch.calls == []

  async def test_refuses_a_plain_http_connect_origin_before_any_call(self) -> None:
    fetch = Fetch(200, {})
    error = await refusal(build(fetch, baseUrl="http://connect.example.se/api/connect/collections").connection(CTX))
    assert (error.code, error.retryable) == ("CONNECTOR_INSECURE_URL", False)
    assert fetch.calls == []


class TestAdaptersThisInstallationRuns:
  """adapters/index.ts and registry.ts, which the TS covered through its callers."""

  @pytest.fixture(autouse=True)
  def _fresh_registry(self) -> Iterator[None]:
    reset_collections_adapters_for_tests()
    yield
    reset_collections_adapters_for_tests()

  def test_resolves_by_the_connection_row_route_and_nothing_is_registered_by_default(self) -> None:
    assert resolve_collections_adapter("fake") is None
    fake = FakeCollectionsAdapter()
    register_collections_adapter(fake)
    assert resolve_collections_adapter("fake") is fake
    assert resolve_collections_adapter("connect") is None

  def test_the_fake_always_and_connect_only_with_a_connector_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "collections_connector_mode", lambda: None)
    assert isinstance(collections_adapters.collections_adapter_for("fake"), FakeCollectionsAdapter)
    # A 'connect' row without a key never falls back to the fake.
    assert collections_adapters.collections_adapter_for("connect") is None

    monkeypatch.setattr(connect, "collections_connector_mode", lambda: UPSTREAM)
    adapter = collections_adapters.collections_adapter_for("connect")
    assert isinstance(adapter, ConnectorCollectionsAdapter)
    assert collections_adapters.collections_adapter_for("connect") is adapter

  def test_an_adapter_registered_earlier_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "collections_connector_mode", lambda: UPSTREAM)
    mine = FakeCollectionsAdapter()
    register_collections_adapter(mine)
    assert collections_adapters.collections_adapter_for("fake") is mine

  def test_a_new_row_is_fake_for_a_sandbox_or_when_asked_for_and_connect_otherwise(self) -> None:
    assert choose_collections_route(sandbox=True, fake_adapter_requested=False) == "fake"
    assert choose_collections_route(sandbox=False, fake_adapter_requested=True) == "fake"
    assert choose_collections_route(sandbox=False, fake_adapter_requested=False) == "connect"
