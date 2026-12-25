"""Port of src/lib/collections/catalogue.ts (early, for invoicing.api.16): the provider behind each capability, read from
Connect's catalogue (GET /api/connect/catalogue). This is where the provider's name, legal identity, terms, data processing terms
and fee wording reach the ledger: nothing about the provider is hard-coded here.

Cached in memory for 5 minutes per process; a failed read answers None and is retried after a minute. Callers fall back to the
name stored on the company's connection row, then to the neutral word, and never hide an open case because the catalogue is
down.
"""

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog

from api.common.port_stub import PortStub
from api.invoices.collections_adapters.fake import FAKE_COLLECTIONS_FEATURES, FAKE_DELIVERY_FEATURES, FAKE_PROVIDER_PROFILE
from api.invoices.collections_port import CollectionsRoute
from api.mcp import service as connect
from api.mcp.connect_catalogue_contract import CATALOGUE_OPERATIONS, CATALOGUE_PATH, safe_parse_features

log = structlog.get_logger("collections/catalogue")

type CatalogueCapabilityEntry = dict[str, Any]
"""{provider: ProviderProfile, features}"""

type ConnectCatalogue = dict[str, CatalogueCapabilityEntry | None]
"""{collections, delivery}"""

CATALOGUE_TTL_MS = 5 * 60_000
CATALOGUE_FAILURE_TTL_MS = 60_000
# The catalogue is on the render path of the settings and invoice pages: answer fast or not at all.
CATALOGUE_TIMEOUT_MS = 5_000


@dataclass(slots=True)
class _Cached:
  value: ConnectCatalogue | None
  expires_at: float


class _State:
  cached: _Cached | None = None
  in_flight: asyncio.Task[ConnectCatalogue | None] | None = None


def _now_ms() -> float:
  return time.time() * 1000


def connector_config() -> dict[str, str] | None:
  """getConnectorConfig, or None until mcp ports it: without it no connector key can be configured."""
  try:
    return connect.get_connector_config()
  except PortStub:
    return None


def parse_catalogue_entries(entries: Sequence[Mapping[str, Any]]) -> ConnectCatalogue:
  """The first valid entry per known capability; unknown capabilities and entries that do not parse are skipped."""
  result: ConnectCatalogue = {"collections": None, "delivery": None}
  for entry in entries:
    capability = entry["capability"]
    if capability not in result or result[capability] is not None:
      continue
    features = safe_parse_features(capability, entry["features"])
    if features.success:
      result[capability] = {"provider": entry["provider"], "features": features.data}
  return result


async def _fetch_catalogue(fetch: Any) -> ConnectCatalogue | None:
  config = connector_config()
  if config is None:
    return None
  try:
    response = await connect.call_connector_operation(
      upstream={"baseUrl": f"{config['baseUrl']}{CATALOGUE_PATH}", "key": config["key"]},
      operation="catalogue.list",
      definition=CATALOGUE_OPERATIONS["list"],
      body=None,
      timeout_ms=CATALOGUE_TIMEOUT_MS,
      fetch=fetch,
    )
    return parse_catalogue_entries(response["entries"])
  except Exception as error:
    log.warning("connect catalogue unavailable", code=getattr(error, "code", None), message=str(error))
    return None


async def _read_and_cache(fetch: Any, now: Callable[[], float]) -> ConnectCatalogue | None:
  value = await _fetch_catalogue(fetch)
  _State.cached = _Cached(value, now() + (CATALOGUE_TTL_MS if value else CATALOGUE_FAILURE_TTL_MS))
  return value


async def get_connect_catalogue(*, fetch: Any = None, now: Callable[[], float] = _now_ms) -> ConnectCatalogue | None:
  """The whole catalogue for this installation's key, or None when there is no key or Connect does not answer. Concurrent
  callers share one read."""
  if _State.cached is not None and _State.cached.expires_at > now():
    return _State.cached.value
  task = _State.in_flight
  if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
    task = _State.in_flight = asyncio.create_task(_read_and_cache(fetch, now))
  return await asyncio.shield(task)


async def get_collections_provider(
  route: CollectionsRoute = "connect", *, fetch: Any = None, now: Callable[[], float] = _now_ms
) -> CatalogueCapabilityEntry | None:
  """The collections provider for a connection route: the fake's own profile for route 'fake' (sandbox and local development
  never read Connect), the catalogue's collections entry otherwise."""
  if route == "fake":
    return {"provider": FAKE_PROVIDER_PROFILE, "features": FAKE_COLLECTIONS_FEATURES}
  catalogue = await get_connect_catalogue(fetch=fetch, now=now)
  return catalogue["collections"] if catalogue else None


async def get_delivery_provider(
  route: CollectionsRoute = "connect", *, fetch: Any = None, now: Callable[[], float] = _now_ms
) -> CatalogueCapabilityEntry | None:
  if route == "fake":
    return {"provider": FAKE_PROVIDER_PROFILE, "features": FAKE_DELIVERY_FEATURES}
  catalogue = await get_connect_catalogue(fetch=fetch, now=now)
  return catalogue["delivery"] if catalogue else None


def reset_catalogue_cache_for_tests() -> None:
  _State.cached = None
  _State.in_flight = None
