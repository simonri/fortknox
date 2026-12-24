"""The Connect adapter for reading a bank (port of src/lib/bank-feed/connect.ts): the only route to the account information
provider for hosted and self-hosted alike. Accounted Connect holds the provider's credentials and client certificate and
serves the AIS family of the contract; this adapter speaks those operations and nothing else.

- One method per operation, plus get_bank_details, the bank operation behind a 24 h in-memory cache (which signing a bank
  offers, its history window and its sparbanker change about never, and the flow asks on every pick). Requests and answers
  are the contract's camelCase JSON; an optional key is left out, never None.
- Availability: a connector key gives the whole installation an adapter. Which company may read its bank this way is the
  door's question (bank_feed_door), never the adapter's.
- Every failure becomes one of bank_feed_errors' typed errors, which the feed and the consent flow branch on.
"""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.mcp import service as connector
from api.transactions.bank_feed_errors import (
  BANK_FEED_NOT_FOUND,
  BankFeedError,
  BankFeedRefusedError,
  BankThrottledError,
  ConsentOverError,
  ProviderUnavailableError,
  RateLimitedError,
)

AIS_CONNECT_TIMEOUT_MS = 30_000
"""Connect's own client timeout is 20 s; wait long enough to hear its answer, its timeout included."""
AIS_SYNC_TIMEOUT_MS = 120_000
"""A transactions read pages through the bank's history; the Enable Banking connector sync allows the same."""
BANK_DETAILS_TTL_MS = 24 * 60 * 60 * 1000
"""How long a bank's details are kept before the service is asked again."""

AFFILIATED_ASPSP_ID_MISSING = "AFFILIATED_ASPSP_ID_MISSING"
"""Our code for a refusal that names the X-AffiliatedASPSP-ID header: the bank takes no request without one of its offices
chosen. The provider answers it as a bare FORMAT_ERROR with the reason only in its prose, which Connect relays as the
envelope's `detail` without a code of its own, so it is named here, the one place a Connect answer becomes a feed error."""

_AFFILIATED_ASPSP_HEADER = re.compile(r"x-affiliatedaspsp-id", re.IGNORECASE)

_UNAVAILABLE_CODES = frozenset(
  {
    "CONNECTOR_AIS_OUTCOME_UNKNOWN",
    "CONNECTOR_AIS_PROVIDER_UNAVAILABLE",
    "CONNECTOR_AIS_PROVIDER_FAILED",
    # The service could not record the redirect's return state; the start may be tried again.
    "CONNECTOR_LEDGER_FAILED",
    "CONNECTOR_RATE_LIMITED",
    connector.CONNECTOR_UNREACHABLE_CODE,
  }
)


def refusal_provider_code(provider_code: str | None, *prose: str | None) -> str | None:
  """refusalProviderCode: the relayed provider code, unless the refusal's prose names the affiliated-bank header. A code
  Connect already classified to something other than the provider's format error is kept."""
  unclassified = not provider_code or js_trim(provider_code).upper() == "FORMAT_ERROR"
  if unclassified and any(text is not None and _AFFILIATED_ASPSP_HEADER.search(text) for text in prose):
    return AFFILIATED_ASPSP_ID_MISSING
  return provider_code


def to_bank_feed_error(error: BaseException, operation: connector.AisOperation) -> BankFeedError:
  """toBankFeedError: what a failed Connect call means for the feed, in the feed's terms."""
  if isinstance(error, BankFeedError):
    return error
  if not isinstance(error, connector.ConnectorCallError):
    return BankFeedRefusedError(f"Connect ais.{operation}: {error}", code="CONNECTOR_FAILED")
  message, status, provider_code = str(error), error.status, error.provider_code
  if status == 410 or error.code == "CONNECTOR_BANK_SESSION_EXPIRED":
    return ConsentOverError(message, status=status, provider_code=provider_code)
  if error.code == "CONNECTOR_BANK_RATE_LIMITED":
    return RateLimitedError(message, status=status, provider_code=provider_code, retry_after_seconds=error.retry_after_seconds)
  if error.code == "CONNECTOR_BANK_THROTTLED":
    return BankThrottledError(message, status=status, provider_code=provider_code, retry_after_seconds=error.retry_after_seconds)
  if error.code == "CONNECTOR_AIS_NOT_FOUND":
    return BankFeedRefusedError(message, code=BANK_FEED_NOT_FOUND, status=status, provider_code=provider_code)
  if error.code == "CONNECTOR_AIS_REFUSED":
    return BankFeedRefusedError(message, code=error.code, status=status, provider_code=refusal_provider_code(provider_code, error.detail, message))
  if error.code in _UNAVAILABLE_CODES:
    return ProviderUnavailableError(message, code=error.code, status=status, provider_code=provider_code)
  if re.fullmatch(r"HTTP_(5[0-9]{2}|429)", error.code):
    return ProviderUnavailableError(message, code=error.code, status=status)
  # Configuration, scope, key, contract and request errors: a person or an operator must act.
  return BankFeedRefusedError(message, code=error.code, status=status, provider_code=provider_code)


@dataclass(frozen=True, slots=True)
class BankFeedConnectDeps:
  """`now` is the clock (epoch ms) the bank-details cache reads."""

  fetch: Any = None
  timeout_ms: float = AIS_CONNECT_TIMEOUT_MS
  sync_timeout_ms: float = AIS_SYNC_TIMEOUT_MS
  now: Callable[[], float] = lambda: time.time() * 1000


# One cache for the process: get_bank_feed_connect makes a fresh adapter on every call. Keyed by BIC; a bank's details are
# the same for every company.
_bank_details_cache: dict[str, tuple[dict[str, Any], float]] = {}


def clear_bank_details_cache() -> None:
  """Forget every cached bank: tests, and an operator who knows a bank changed."""
  _bank_details_cache.clear()


class BankFeedConnect:
  """createBankFeedConnect: the AIS family as typed methods; every call carries the company and, where the contract wants
  one, the party."""

  def __init__(self, upstream: dict[str, str], deps: BankFeedConnectDeps | None = None) -> None:
    self._upstream = upstream
    self._deps = deps or BankFeedConnectDeps()

  async def _call(self, operation: connector.AisOperation, company_id: str, body: Mapping[str, Any], timeout_ms: float | None = None) -> Any:
    try:
      return await connector.call_connector_operation(
        upstream=self._upstream,
        operation=f"ais.{operation}",
        definition=connector.AIS_OPERATIONS[operation],
        body=body,
        company_id=company_id,
        timeout_ms=self._deps.timeout_ms if timeout_ms is None else timeout_ms,
        fetch=self._deps.fetch,
      )
    except Exception as error:
      mapped = to_bank_feed_error(error, operation)
      if mapped is error:
        raise
      raise mapped from error

  async def banks(self, company_id: str) -> list[dict[str, Any]]:
    return (await self._call("banks", company_id, {"country": "SE"}))["banks"]

  async def bank(self, company_id: str, bic: str) -> dict[str, Any]:
    return await self._call("bank", company_id, {"bic": bic})

  async def get_bank_details(self, company_id: str, bic: str) -> dict[str, Any]:
    """`bank`, answered from the in-memory cache for BANK_DETAILS_TTL_MS."""
    key = bic.upper()
    cached = _bank_details_cache.get(key)
    if cached is not None and cached[1] > self._deps.now():
      return cached[0]
    details = await self.bank(company_id, bic)
    _bank_details_cache[key] = (details, self._deps.now() + BANK_DETAILS_TTL_MS)
    return details

  async def create_consent(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, validUntil?, accounts?, replacesConsentId?, replacedPersonalNumber?}."""
    return await self._call("createConsent", company_id, input_)

  async def start_consent_signing(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId, method, returnUrl?, returnState?}, the last two with method 'redirect'."""
    return await self._call("startConsentSigning", company_id, input_)

  async def poll_consent_signing(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId, providerAuthorisationId, method}."""
    return await self._call("pollConsentSigning", company_id, input_)

  async def consent_status(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId}."""
    return await self._call("consentStatus", company_id, input_)

  async def accounts(self, company_id: str, input_: Mapping[str, Any]) -> list[dict[str, Any]]:
    """`input_`: {party, consentId, withBalance?}."""
    return (await self._call("accounts", company_id, input_))["accounts"]

  async def balances(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId, accountUid}."""
    return await self._call("balances", company_id, input_)

  async def sync_transactions(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId, accountUid, accountCurrency, accountUsage?, dateFrom, dateTo?}."""
    return await self._call("syncTransactions", company_id, input_, self._deps.sync_timeout_ms)

  async def revoke_consent(self, company_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
    """`input_`: {party, consentId}."""
    return await self._call("revokeConsent", company_id, input_)


class _Unset(Enum):
  UNSET = 0


UNSET = _Unset.UNSET
_override: BankFeedConnect | None | _Unset = UNSET


def _ais_connector_mode() -> dict[str, str] | None:
  try:
    return connector.ais_connector_mode()
  except PortStub:
    # mcp's connector routing is not ported yet: no connector key can be configured, so there is no adapter.
    return None


def get_bank_feed_connect() -> BankFeedConnect | None:
  """getBankFeedConnect: the installation's adapter, or None without a connector key."""
  if not isinstance(_override, _Unset):
    return _override
  upstream = _ais_connector_mode()
  return BankFeedConnect(upstream) if upstream else None


def set_bank_feed_connect_for_tests(adapter: BankFeedConnect | None | _Unset) -> None:
  """Tests only: a fake adapter (or None for a dark installation); UNSET restores the environment-driven one."""
  global _override
  _override = adapter
