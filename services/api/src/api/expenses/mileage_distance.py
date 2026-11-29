"""Driving-distance suggestion for the körjournal trip form: port of src/lib/mileage/distance.ts (ported early by
purchasing.api.01 for GET /mileage/distance).

Resolved from free OpenStreetMap services: Nominatim (geocoding) + OSRM (routing). Suggestion-only: every failure
path resolves to None and the user always confirms or edits the value, so a wrong match can never book itself.
Lookups go through the API so the user's addresses never reach OSM from their browser, and the politeness caches are
shared here.
"""

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypedDict

import httpx
import structlog

from api.companies.branding_config import get_branding
from api.money import js_math_round

log = structlog.get_logger("mileage-distance")


class DistanceSuggestion(TypedDict):
  distance_km: float  # one-way driving distance, rounded to 1 decimal like stored trips
  from_label: str  # what the geocoder matched, shown in the UI for trust
  to_label: str


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# FOSSGIS e.V.'s public OSRM instance (the one osm.org itself routes with): no non-commercial restriction; its policy
# asks for max 1 req/s, a valid User-Agent and visible attribution.
OSRM_URL = "https://routing.openstreetmap.de/routed-car/route/v1/driving"
REQUEST_TIMEOUT_S = 5.0
DEFAULT_MIN_INTERVAL_MS = 1_100
HIT_TTL_S = 24 * 60 * 60
MISS_TTL_S = 10 * 60  # misses retry sooner: the address may not be typed out fully yet
CACHE_MAX_ENTRIES = 500
MAX_QUEUE_WAIT_MS = 3_000
# Newline never survives normalize_query, so it is a collision-free separator between the two endpoints.
ROUTE_CACHE_SEPARATOR = "\n"


def user_agent() -> str:
  """Nominatim's usage policy requires an identifying User-Agent (the TS's 'Accounted korjournal (https://accounted.se)',
  with Fortknox's branding)."""
  branding = get_branding()
  return f"{branding.app_name} korjournal ({branding.app_url})"


# A fetch: (url, headers) -> (status, json body).
type FetchImpl = Callable[[str, dict[str, str]], Awaitable[tuple[int, Any]]]


async def _httpx_fetch(url: str, headers: dict[str, str]) -> tuple[int, Any]:
  async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
    res = await client.get(url, headers=headers)
    return res.status_code, (res.json() if res.status_code < 400 else None)


@dataclass(slots=True)
class _Entry:
  value: Any
  expires: float


_geocode_cache: OrderedDict[str, _Entry] = OrderedDict()
_suggestion_cache: OrderedDict[str, _Entry] = OrderedDict()
_nominatim_next_slot = 0.0


def clear_distance_caches_for_tests() -> None:
  global _nominatim_next_slot
  _geocode_cache.clear()
  _suggestion_cache.clear()
  _nominatim_next_slot = 0.0


def _now_ms() -> float:
  return time.time() * 1000


def _cache_get(cache: OrderedDict[str, _Entry], key: str) -> _Entry | None:
  entry = cache.get(key)
  if entry is None:
    return None
  if entry.expires < _now_ms():
    del cache[key]
    return None
  return entry


def _cache_set(cache: OrderedDict[str, _Entry], key: str, value: Any, ttl_s: float) -> None:
  if len(cache) >= CACHE_MAX_ENTRIES:
    cache.popitem(last=False)  # insertion order: evict the oldest
  cache.pop(key, None)
  cache[key] = _Entry(value, _now_ms() + ttl_s * 1000)


_WS = re.compile(r"\s+")


def normalize_query(value: str) -> str:
  return _WS.sub(" ", value.strip().lower())


class _QueueSaturated(Exception):
  pass


async def _wait_for_nominatim_slot(min_interval_ms: float) -> None:
  """In-instance politeness spacing for live Nominatim calls; a lookup that would wait longer than MAX_QUEUE_WAIT_MS
  bails out (uncached) without reserving a slot."""
  global _nominatim_next_slot
  now = _now_ms()
  wait_ms = _nominatim_next_slot - now
  if wait_ms > MAX_QUEUE_WAIT_MS:
    raise _QueueSaturated("geocoding queue saturated")
  _nominatim_next_slot = max(now, _nominatim_next_slot) + min_interval_ms
  if wait_ms > 0:
    await asyncio.sleep(wait_ms / 1000)


async def _geocode(query: str, fetch: FetchImpl, min_interval_ms: float) -> dict[str, Any] | None:
  key = normalize_query(query)
  cached = _cache_get(_geocode_cache, key)
  if cached is not None:
    return cached.value
  await _wait_for_nominatim_slot(min_interval_ms)
  url = str(httpx.URL(NOMINATIM_URL, params={"q": query.strip(), "format": "jsonv2", "limit": "1"}))
  status, body = await fetch(url, {"User-Agent": user_agent(), "Accept-Language": "sv"})
  if status >= 400:
    raise RuntimeError(f"Nominatim responded {status}")
  first = body[0] if isinstance(body, list) and body else None
  hit = first if isinstance(first, dict) and first.get("lat") and first.get("lon") else None
  _cache_set(_geocode_cache, key, hit, HIT_TTL_S if hit else MISS_TTL_S)
  return hit


async def _fetch_route_km(from_hit: dict[str, Any], to_hit: dict[str, Any], fetch: FetchImpl) -> float | None:
  coords = f"{from_hit['lon']},{from_hit['lat']};{to_hit['lon']},{to_hit['lat']}"
  status, body = await fetch(f"{OSRM_URL}/{coords}?overview=false", {"User-Agent": user_agent()})
  if status >= 400:
    raise RuntimeError(f"OSRM responded {status}")
  routes = body.get("routes") if isinstance(body, dict) and body.get("code") == "Ok" else None
  meters = routes[0].get("distance") if isinstance(routes, list) and routes and isinstance(routes[0], dict) else None
  if not isinstance(meters, int | float) or isinstance(meters, bool):
    return None
  km = js_math_round(meters / 100) / 10
  # Guard the ROUNDED value: 30 m rounds to 0.0 km, which the trip form rejects.
  return km if km > 0 else None


async def fetch_distance_suggestion(from_: str, to: str, *, fetch: FetchImpl | None = None, min_interval_ms: float | None = None) -> DistanceSuggestion | None:
  """A one-way driving-distance suggestion between two free-text locations, or None when either end cannot be
  geocoded, no route exists or an upstream call fails."""
  fetch_impl = fetch or _httpx_fetch
  interval = DEFAULT_MIN_INTERVAL_MS if min_interval_ms is None else min_interval_ms
  route_key = normalize_query(from_) + ROUTE_CACHE_SEPARATOR + normalize_query(to)
  cached = _cache_get(_suggestion_cache, route_key)
  if cached is not None:
    return cached.value
  try:
    # Sequential on purpose: Nominatim's policy forbids parallel requests.
    from_hit = await _geocode(from_, fetch_impl, interval)
    to_hit = await _geocode(to, fetch_impl, interval) if from_hit else None
    if not from_hit or not to_hit:
      _cache_set(_suggestion_cache, route_key, None, MISS_TTL_S)
      return None
    km = await _fetch_route_km(from_hit, to_hit, fetch_impl)
    if km is None:
      _cache_set(_suggestion_cache, route_key, None, MISS_TTL_S)
      return None
    suggestion: DistanceSuggestion = {"distance_km": km, "from_label": from_hit["display_name"], "to_label": to_hit["display_name"]}
    _cache_set(_suggestion_cache, route_key, suggestion, HIT_TTL_S)
    return suggestion
  except Exception as error:
    # Upstream hiccups are not cached: the next debounced attempt may succeed.
    log.warning("suggestion lookup failed", error=str(error))
    return None
