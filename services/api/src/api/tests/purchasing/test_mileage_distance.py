"""Port of src/lib/mileage/__tests__/distance.test.ts (purchasing.api.04) over api.expenses.mileage_distance.

The TS passed a mocked fetchImpl; here `fetch=` is the same seam, answering (status, json body) per call. Every call
passes min_interval_ms=0 (except the politeness-bound case) so tests never sleep for the Nominatim spacing."""

from collections.abc import Iterator
from typing import Any

import pytest
from api.expenses.mileage_distance import clear_distance_caches_for_tests, fetch_distance_suggestion

pytestmark = pytest.mark.asyncio

OSRM_OK = {"code": "Ok", "routes": [{"distance": 47_250}]}


def geocode_hit(lat: str, lon: str, name: str) -> list[dict[str, str]]:
  return [{"lat": lat, "lon": lon, "display_name": name}]


class FakeFetch:
  """vi.fn() with mockResolvedValueOnce answers (queued) and an optional mockResolvedValue fallback."""

  def __init__(self, *once: tuple[int, Any], always: tuple[int, Any] | None = None) -> None:
    self.queue = list(once)
    self.always = always
    self.calls: list[str] = []

  async def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, Any]:
    self.calls.append(url)
    if self.queue:
      return self.queue.pop(0)
    if self.always is None:
      raise RuntimeError("no queued response")
    return self.always


def ok(body: Any) -> tuple[int, Any]:
  return 200, body


@pytest.fixture(autouse=True)
def _clear_caches() -> Iterator[None]:
  clear_distance_caches_for_tests()
  yield
  clear_distance_caches_for_tests()


async def suggest(from_: str, to: str, fetch: FakeFetch, min_interval_ms: float = 0) -> Any:
  return await fetch_distance_suggestion(from_, to, fetch=fetch, min_interval_ms=min_interval_ms)


async def test_geocodes_both_endpoints_and_returns_the_osrm_distance_rounded_to_1_decimal() -> None:
  fetch = FakeFetch(ok(geocode_hit("56.87", "14.80", "Växjö, Sverige")), ok(geocode_hit("56.89", "14.55", "Alvesta, Sverige")), ok(OSRM_OK))
  result = await suggest("Växjö", "Alvesta", fetch)
  assert result == {"distance_km": 47.3, "from_label": "Växjö, Sverige", "to_label": "Alvesta, Sverige"}
  assert len(fetch.calls) == 3
  assert "nominatim.openstreetmap.org" in fetch.calls[0]
  # FOSSGIS instance on purpose: the project-osrm.org demo server is restricted to non-commercial use.
  assert "routing.openstreetmap.de" in fetch.calls[2]
  # OSRM wants lon,lat ordering.
  assert "14.80,56.87;14.55,56.89" in fetch.calls[2]


async def test_returns_null_and_skips_the_second_geocode_when_the_first_endpoint_has_no_match() -> None:
  fetch = FakeFetch(ok([]))
  assert await suggest("hemma", "Alvesta", fetch) is None
  assert len(fetch.calls) == 1


async def test_returns_null_when_osrm_finds_no_route() -> None:
  fetch = FakeFetch(ok(geocode_hit("56.87", "14.80", "A")), ok(geocode_hit("56.89", "14.55", "B")), ok({"code": "NoRoute", "routes": []}))
  assert await suggest("A", "B", fetch) is None


async def test_returns_null_on_an_upstream_failure_instead_of_throwing() -> None:
  fetch = FakeFetch(always=(503, {}))
  assert await suggest("Växjö", "Alvesta", fetch) is None


async def test_serves_repeat_lookups_from_cache_without_new_upstream_calls() -> None:
  fetch = FakeFetch(ok(geocode_hit("56.87", "14.80", "A")), ok(geocode_hit("56.89", "14.55", "B")), ok(OSRM_OK))
  first = await suggest("Växjö", "Alvesta", fetch)
  # Same route, differently cased/spaced: normalizes to the same cache key.
  second = await suggest("  växjö ", "ALVESTA", fetch)
  assert second == first
  assert len(fetch.calls) == 3


async def test_caches_a_miss_so_half_typed_routes_are_not_re_queried_immediately() -> None:
  fetch = FakeFetch(always=ok([]))
  await suggest("hemma", "jobbet", fetch)
  await suggest("hemma", "jobbet", fetch)
  assert len(fetch.calls) == 1


async def test_does_not_suggest_a_distance_that_rounds_to_0_km() -> None:
  fetch = FakeFetch(ok(geocode_hit("56.87", "14.80", "A")), ok(geocode_hit("56.87", "14.80", "B")), ok({"code": "Ok", "routes": [{"distance": 30}]}))
  assert await suggest("Storgatan 1", "Storgatan 3", fetch) is None


async def test_does_not_collide_cache_keys_when_an_address_contains_the_pipe_character() -> None:
  fetch = FakeFetch(
    ok(geocode_hit("59.40", "17.94", "Kista|Stockholm")),
    ok(geocode_hit("59.86", "17.64", "Uppsala")),
    ok({"code": "Ok", "routes": [{"distance": 60_000}]}),
    ok(geocode_hit("59.40", "17.94", "Kista")),
    ok(geocode_hit("59.33", "18.06", "Stockholm|Uppsala")),
    ok({"code": "Ok", "routes": [{"distance": 12_000}]}),
  )
  a = await suggest("Kista|Stockholm", "Uppsala", fetch)
  # Same '|'-joined text, different route: must NOT be served a's cache.
  b = await suggest("Kista", "Stockholm|Uppsala", fetch)
  assert a is not None and a["distance_km"] == 60
  assert b is not None and b["distance_km"] == 12
  assert len(fetch.calls) == 6


async def test_bails_out_instead_of_queueing_when_the_politeness_wait_exceeds_the_bound() -> None:
  fetch = FakeFetch(ok(geocode_hit("56.87", "14.80", "Växjö, Sverige")), ok(OSRM_OK))
  # 'Växjö'/'växjö' share a geocode cache entry, so the first lookup makes one live Nominatim call and reserves one 10s
  # slot. The next uncached route would have to wait far past MAX_QUEUE_WAIT_MS and must bail to None without any
  # upstream call instead of holding the handler open.
  first = await suggest("Växjö", "växjö", fetch, min_interval_ms=10_000)
  second = await suggest("Ljungby", "Markaryd", fetch, min_interval_ms=10_000)
  assert first is not None and first["distance_km"] == 47.3
  assert second is None
  assert len(fetch.calls) == 2
