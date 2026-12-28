"""Port of src/lib/collections/__tests__/catalogue.test.ts."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from api.invoices.collections_adapters.fake import FAKE_PROVIDER_PROFILE
from api.invoices.collections_catalogue import (
  CATALOGUE_FAILURE_TTL_MS,
  CATALOGUE_TTL_MS,
  get_collections_provider,
  get_connect_catalogue,
  get_delivery_provider,
  parse_catalogue_entries,
  reset_catalogue_cache_for_tests,
)
from api.mcp import service as connect
from api.tests.invoicing.collections_fakes import CATALOGUE_RESPONSE, COLLECTIONS_FEATURES, PROVIDER_PROFILE, fake_connector


class Fetch:
  """globalThis.fetch towards Connect: a 200 with `body`, or a network failure when there is none."""

  def __init__(self, body: Any = CATALOGUE_RESPONSE) -> None:
    self.body = body
    self.calls: list[tuple[str, dict[str, Any]]] = []

  async def __call__(self, url: str, init: dict[str, Any]) -> httpx.Response:
    self.calls.append((url, init))
    await asyncio.sleep(0)
    if self.body is None:
      raise TypeError("fetch failed")
    return httpx.Response(200, content=json.dumps(self.body))


class Clock:
  def __init__(self) -> None:
    self.now = 1_000_000.0

  def __call__(self) -> float:
    return self.now


@pytest.fixture(autouse=True)
def _connector(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  reset_catalogue_cache_for_tests()
  fake_connector(monkeypatch)
  monkeypatch.setattr(connect, "get_connector_config", lambda: {"key": "gnubok_ck_x", "baseUrl": "https://connect.example.se"})
  yield
  reset_catalogue_cache_for_tests()


class TestParseCatalogueEntries:
  def test_keeps_the_first_valid_entry_per_known_capability_and_skips_unknown_or_broken_ones(self) -> None:
    parsed = parse_catalogue_entries(
      [
        {"capability": "payroll", "provider": PROVIDER_PROFILE, "features": {}},
        {"capability": "collections", "provider": PROVIDER_PROFILE, "features": {"startSteps": "nope"}},
        {"capability": "collections", "provider": {**PROVIDER_PROFILE, "displayName": "Second"}, "features": {**COLLECTIONS_FEATURES}},
        {"capability": "collections", "provider": {**PROVIDER_PROFILE, "displayName": "Third"}, "features": {**COLLECTIONS_FEATURES}},
      ]
    )
    assert parsed["collections"] is not None
    assert parsed["collections"]["provider"]["displayName"] == "Second"
    assert parsed["delivery"] is None


@pytest.mark.asyncio
class TestGetConnectCatalogue:
  async def test_reads_the_catalogue_with_the_connector_key_and_the_contract_version(self) -> None:
    fetch = Fetch()
    catalogue = await get_connect_catalogue(fetch=fetch)
    assert catalogue is not None and catalogue["collections"] is not None and catalogue["delivery"] is not None
    assert catalogue["collections"]["provider"]["displayName"] == "Acme Inkasso"
    assert catalogue["delivery"]["features"]["followUp"] == "optional"
    [(url, init)] = fetch.calls
    assert (url, init["method"]) == ("https://connect.example.se/api/connect/catalogue", "GET")
    assert init["headers"]["Authorization"] == "Bearer gnubok_ck_x"
    assert init["headers"]["X-Connect-Contract-Version"] == connect.CONTRACT_VERSION
    assert "X-Connector-Company" not in init["headers"]

  async def test_is_none_without_a_connector_key_and_calls_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "get_connector_config", lambda: None)
    fetch = Fetch()
    assert await get_connect_catalogue(fetch=fetch) is None
    assert fetch.calls == []

  async def test_caches_a_good_answer_for_five_minutes(self) -> None:
    fetch, clock = Fetch(), Clock()
    await get_connect_catalogue(fetch=fetch, now=clock)
    clock.now += CATALOGUE_TTL_MS - 1
    await get_connect_catalogue(fetch=fetch, now=clock)
    assert len(fetch.calls) == 1
    clock.now += 2
    await get_connect_catalogue(fetch=fetch, now=clock)
    assert len(fetch.calls) == 2
    assert CATALOGUE_TTL_MS == 5 * 60 * 1000

  async def test_answers_none_when_connect_is_down_or_answers_garbage_and_asks_again_after_a_minute(self) -> None:
    down, clock = Fetch(None), Clock()
    assert await get_connect_catalogue(fetch=down, now=clock) is None
    assert await get_connect_catalogue(fetch=down, now=clock) is None
    assert len(down.calls) == 1
    clock.now += CATALOGUE_FAILURE_TTL_MS + 1
    garbage = Fetch({"entries": "x"})
    assert await get_connect_catalogue(fetch=garbage, now=clock) is None
    assert (len(garbage.calls), CATALOGUE_FAILURE_TTL_MS) == (1, 60_000)

  async def test_shares_one_request_between_concurrent_readers(self) -> None:
    fetch = Fetch()
    first, second = await asyncio.gather(get_connect_catalogue(fetch=fetch), get_connect_catalogue(fetch=fetch))
    assert len(fetch.calls) == 1
    assert first is not None and first is second


@pytest.mark.asyncio
class TestProviderByRoute:
  async def test_answers_the_fake_profile_for_the_fake_route_without_reading_connect(self) -> None:
    fetch = Fetch()
    collections, delivery = await get_collections_provider("fake", fetch=fetch), await get_delivery_provider("fake", fetch=fetch)
    assert collections is not None and delivery is not None
    assert collections["provider"] == FAKE_PROVIDER_PROFILE
    assert delivery["features"]["methods"] == ["post", "kivra", "einvoice_bank"]
    assert fetch.calls == []

  async def test_answers_the_catalogue_entry_for_the_connect_route(self) -> None:
    provider = await get_collections_provider("connect", fetch=Fetch())
    assert provider is not None
    assert provider["provider"]["ref"] == "acme-inkasso"
