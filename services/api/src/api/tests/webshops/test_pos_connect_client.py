"""The POS Connect client (port of src/lib/pos-sales/__tests__/connect-client.test.ts)."""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.tests.webshops.pos_day_model import pos_day
from api.webshop_orders.pos_connect_client import (
  POS_CONNECT_PROTOCOL_ERROR,
  POS_CONNECT_UNCONFIGURED,
  POS_CONNECT_UNREACHABLE,
  PosConnectDeps,
  PosConnectError,
  connect_pos_venue,
  disconnect_pos_connection,
  fetch_pos_day,
  is_pos_connect_configured,
  list_pos_venues,
)

pytestmark = pytest.mark.asyncio

CONFIG = {"baseUrl": "https://connect.example.se", "key": "gnubok_ck_test_key_value_123456"}
COMPANY = "7f1c2e3a-4b5d-4c6e-8f70-9a1b2c3d4e5f"
HANDLE = "pos_handle_abcdefghijklmnop"


class Connect:
  """The service: one answer, and the calls it got."""

  def __init__(self, answer: httpx.Response | Exception, config: dict[str, str] | None = CONFIG) -> None:
    self.answer = answer
    self.calls: list[tuple[str, Any]] = []
    self.deps = PosConnectDeps(fetch=self._fetch, config=config, configured=True)

  async def _fetch(self, url: str, init: Any) -> httpx.Response:
    self.calls.append((url, init))
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer

  @property
  def body(self) -> Any:
    return json.loads(self.calls[0][1]["body"])


def day_answer(**day: Any) -> dict[str, Any]:
  return {
    "provider": "heynow",
    "venueRef": "5550000000000001",
    "day": pos_day(**day),
    "raw": {"contentType": "application/json", "body": "{}", "sha256": "a" * 64},
    "fetchedAt": "2026-10-01T04:15:00Z",
  }


class TestPosConnectClient:
  async def test_posts_with_the_key_the_company_and_the_connection_handle(self) -> None:
    connect = Connect(httpx.Response(200, json=day_answer()))
    answer = await fetch_pos_day(COMPANY, HANDLE, "2026-09-30", connect.deps)
    assert answer["day"]["sales"]["gross"] == Decimal(112)
    url, init = connect.calls[0]
    assert url == "https://connect.example.se/api/connect/pos/day"
    assert init["method"] == "POST"
    assert init["headers"]["Authorization"] == f"Bearer {CONFIG['key']}"
    assert init["headers"]["X-Connector-Company"] == COMPANY
    assert init["headers"]["X-Connector-Connection"] == HANDLE
    assert connect.body == {"businessDate": "2026-09-30"}
    assert init["redirect"] == "error"

  async def test_sends_the_organisation_number_when_listing_and_connecting(self) -> None:
    venues = Connect(httpx.Response(200, json={"venues": [], "providers": [], "serverTime": "2026-10-01T00:00:00Z"}))
    await list_pos_venues(COMPANY, "5566778899", venues.deps)
    assert venues.body == {"orgNumber": "5566778899"}

    provider = {"ref": "heynow", "displayName": "Heynow", "legalName": None, "portalUrl": None, "supportUrl": None, "accessRequestSv": None}
    connect = Connect(
      httpx.Response(
        200,
        json={
          "connectionHandle": "pos_" + "x" * 40,
          "provider": provider,
          "venueRef": "5550000000000001",
          "venueName": "Restaurang Exempel",
          "connectedAt": "2026-10-01T00:00:00Z",
        },
      )
    )
    connection = await connect_pos_venue(COMPANY, provider="heynow", venue_ref="5550000000000001", org_number="5566778899", deps=connect.deps)
    assert connection["venueName"] == "Restaurang Exempel"
    assert connect.body == {"provider": "heynow", "venueRef": "5550000000000001", "orgNumber": "5566778899"}
    assert "X-Connector-Connection" not in connect.calls[0][1]["headers"]

  async def test_carries_the_code_the_retry_hint_and_retry_after_from_an_envelope(self) -> None:
    envelope = {"error": "wait", "code": "CONNECTOR_POS_PROVIDER_RATE_LIMITED", "retryable": True}
    connect = Connect(httpx.Response(429, json=envelope, headers={"retry-after": "1200"}))
    with pytest.raises(PosConnectError) as refused:
      await fetch_pos_day(COMPANY, HANDLE, "2026-09-30", connect.deps)
    error = refused.value
    assert (error.code, error.status, error.retryable, error.retry_after_sec) == ("CONNECTOR_POS_PROVIDER_RATE_LIMITED", 429, True, 1200)

  async def test_the_envelope_decides_over_the_status_whether_to_retry(self) -> None:
    connect = Connect(httpx.Response(500, json={"error": "no", "code": "CONNECTOR_KEY_SUSPENDED", "retryable": False}))
    with pytest.raises(PosConnectError) as refused:
      await fetch_pos_day(COMPANY, HANDLE, "2026-09-30", connect.deps)
    assert refused.value.retryable is False

  async def test_answers_http_status_for_a_body_that_is_not_an_envelope(self) -> None:
    with pytest.raises(PosConnectError) as refused:
      await disconnect_pos_connection(COMPANY, HANDLE, Connect(httpx.Response(503, text="<html>")).deps)
    assert (refused.value.code, refused.value.retryable) == ("HTTP_503", True)

  async def test_refuses_an_answer_that_breaks_the_contract(self) -> None:
    with pytest.raises(PosConnectError) as refused:
      await fetch_pos_day(COMPANY, HANDLE, "2026-09-30", Connect(httpx.Response(200, json=day_answer(currency="sek"))).deps)
    assert (refused.value.code, refused.value.retryable) == (POS_CONNECT_PROTOCOL_ERROR, False)

  async def test_reports_an_unreachable_service_as_retryable(self) -> None:
    with pytest.raises(PosConnectError) as refused:
      await list_pos_venues(COMPANY, "5566778899", Connect(TypeError("fetch failed")).deps)
    assert (refused.value.code, refused.value.retryable) == (POS_CONNECT_UNREACHABLE, True)

  async def test_is_unavailable_without_a_key_and_refuses_a_plain_http_origin(self) -> None:
    keyless = PosConnectDeps(config=None, configured=True)
    assert is_pos_connect_configured(keyless) is False
    assert is_pos_connect_configured(PosConnectDeps(config=CONFIG, configured=True)) is True
    with pytest.raises(PosConnectError) as refused:
      await list_pos_venues(COMPANY, "5566778899", keyless)
    assert refused.value.code == POS_CONNECT_UNCONFIGURED

    plain = Connect(httpx.Response(200, json={}), {**CONFIG, "baseUrl": "http://connect.example.se"})
    with pytest.raises(PosConnectError) as refused:
      await list_pos_venues(COMPANY, "5566778899", plain.deps)
    assert refused.value.code == POS_CONNECT_UNCONFIGURED
    assert plain.calls == []
