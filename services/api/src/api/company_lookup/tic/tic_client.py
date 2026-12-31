"""TIC's Lens API (v2) through our proxy, FORTKNOX_TIC_API_PROXY_URL (port of src/extensions/general/tic/lib/tic-client.ts).

The proxy targets lens-api.tic.io and adds its API key, so none is needed here. The documents are Lens's own (tic-types.ts), as it sends
them. Every function takes what its call is charged to: `purpose` and, for mcp_lookup, the `subject` who spends (api.company_lookup.tic_budget)."""

import json
import re
import time
from typing import Any, Final

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.fetch_with_timeout import is_timeout_error
from api.common.invariants.org_number import swedish_number_kind
from api.common.js_error import error_message
from api.common.zod import compile_js_regex, js_trim
from api.company_lookup.tic.lens_status import is_lens_document_ceased
from api.company_lookup.tic.tic_types import (
  TICAPIError,
  TICBeneficialOwnerNotificationRaw,
  TICCompanyDocument,
  TICCompanyResponse,
  TICCompanyStatusEntry,
  TICDocument,
  TICFiscalYear,
  TICPayrollSummary,
  TICRepresentatives,
)
from api.company_lookup.tic_budget.budget import reserve_tic_call
from api.company_lookup.tic_budget.cache import read_tic_response_cache, write_tic_response_cache
from api.company_lookup.tic_budget.proxy import tic_proxy_headers
from api.customers.personal_number_shape import expand_personnummer_to_12
from api.mailer.community_templates import encode_uri_component
from api.settings import settings

TIC_API_TIMEOUT_MS: Final = 15_000

# In-process cache of answers. Onboarding asks for the same org number two or three times within seconds; five minutes collapses that into one
# paid call, and stale data does not matter (TIC's changes on filing cycles measured in days).
CACHE_TTL_SECONDS: Final = 5 * 60
CACHE_MAX_ENTRIES: Final = 500
_proxy_cache: dict[str, tuple[float, Any]] = {}

_SEPARATORS = compile_js_regex(r"[\s-]")
_TEN_DIGITS = re.compile(r"[0-9]{10}")


def _cache_get(key: str) -> tuple[Any] | None:
  entry = _proxy_cache.get(key)
  if entry is None:
    return None
  expires_at, value = entry
  if expires_at < time.monotonic():
    del _proxy_cache[key]
    return None
  return (value,)


def _cache_set(key: str, value: Any) -> None:
  if len(_proxy_cache) >= CACHE_MAX_ENTRIES:
    for oldest in list(_proxy_cache)[: max(1, CACHE_MAX_ENTRIES // 10)]:
      del _proxy_cache[oldest]
  _proxy_cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, value)


async def tic_api_fetch(endpoint: str, *, purpose: str | None = None, subject: str | None = None) -> Any:
  """GET a Lens path; None for a 404. The in-process cache and then the shared one answer first and cost nothing; every other call spends
  one unit of the monthly budget. A spent budget raises the same RATE_LIMIT_EXCEEDED as TIC's own 429."""
  if not settings.TIC_API_PROXY_URL:
    raise TICAPIError("FORTKNOX_TIC_API_PROXY_URL is not configured", None, "NOT_CONFIGURED")

  cached = _cache_get(endpoint)
  if cached is not None:
    return cached[0]
  shared = await read_tic_response_cache(endpoint)
  if shared is not None:
    _cache_set(endpoint, shared.value)
    return shared.value

  reservation = await reserve_tic_call(purpose=purpose, subject=subject)
  if not reservation.ok:
    raise TICAPIError(f"TIC call budget exhausted ({reservation.scope})", 429, "RATE_LIMIT_EXCEEDED")

  try:
    response = await fetch_module.fetch(
      f"{settings.TIC_API_PROXY_URL}?endpoint={encode_uri_component(endpoint)}",
      {"headers": tic_proxy_headers(), "signal": AbortSignal.timeout(TIC_API_TIMEOUT_MS)},
    )
    if not response.is_success:
      await response.aclose()
      if response.status_code == 404:
        # Kept, so a mistyped org number does not spend a call per keystroke. A 429 is not: the next call after the window must get through.
        _cache_set(endpoint, None)
        return None
      if response.status_code == 429:
        raise TICAPIError("Rate limit exceeded", 429, "RATE_LIMIT_EXCEEDED")
      raise TICAPIError(f"TIC API error: {response.reason_phrase}", response.status_code)
    body = json.loads(await response.aread())
  except TICAPIError:
    raise
  except Exception as error:
    if is_timeout_error(error):
      raise TICAPIError("Request timeout", None, "TIMEOUT") from error
    raise TICAPIError(f"Failed to fetch from TIC: {error_message(error)}") from error
  _cache_set(endpoint, body)
  await write_tic_response_cache(endpoint, body)
  return body


def _lens_query_number(cleaned: str) -> str:
  """Lens stores a sole trader under a 16-digit number made from the 12-digit personnummer; the bare 10 digits only ever match fuzzily,
  which is how a personnummer once resolved to an unrelated foundation. So a personnummer gets its century; other numbers pass through."""
  if not _TEN_DIGITS.fullmatch(cleaned) or swedish_number_kind(cleaned) != "person":
    return cleaned
  return expand_personnummer_to_12(cleaned) or cleaned


def _documents(data: TICCompanyResponse | None) -> list[TICCompanyDocument]:
  if not data or data.get("found") == 0:
    return []
  return [document for hit in data.get("hits") or [] if (document := hit.get("document"))]


async def search_company_by_org_number(org_number: str, *, purpose: str | None = None, subject: str | None = None) -> TICCompanyDocument | None:
  """The company's Lens document, or None.

  The search is typo-tolerant: a number that is not in the index comes back as the closest lookalike, an unrelated company. A hit is only
  accepted when its number is the one asked for or embeds it (a sole trader's 16 digits embed the 10-digit personnummer)."""
  cleaned = _SEPARATORS.sub("", org_number)
  data = await tic_api_fetch(f"/search-public/companies?q={_lens_query_number(cleaned)}&query_by=registrationNumber", purpose=purpose, subject=subject)

  def related(document: TICCompanyDocument) -> bool:
    returned = _SEPARATORS.sub("", document.get("registrationNumber") or "")
    if not returned:
      return False
    if returned == cleaned:
      return True
    # Every Swedish identifier has at least 10 digits; the floor keeps a fragment from matching a stranger's number.
    return len(cleaned) >= 10 and len(returned) >= 10 and (cleaned in returned or returned in cleaned)

  return _preferred_registration([document for document in _documents(data) if related(document)])


def _preferred_registration(docs: list[TICCompanyDocument]) -> TICCompanyDocument | None:
  """A person can register an enskild firma more than once, and Lens holds one document per registration, ranked by text relevance. An active
  registration beats a ceased one, and among equals the most recently registered wins, the first one on a tie."""
  return max(docs, key=lambda doc: (not is_lens_document_ceased(doc), doc.get("registrationDate") or 0), default=None)


async def search_companies_by_name(query: str, limit: int = 5, *, purpose: str | None = None, subject: str | None = None) -> list[TICCompanyDocument]:
  """Free-text search by name: at most `limit` documents, best first. They have the shape of an org-number hit, so a picked one never costs
  a second Lens call."""
  trimmed = js_trim(query)
  if not trimmed:
    return []
  data = await tic_api_fetch(
    f"/search-public/companies?q={encode_uri_component(trimmed)}&query_by=names.nameOrIdentifier&per_page={limit}", purpose=purpose, subject=subject
  )
  return [document for document in _documents(data) if document.get("registrationNumber")][:limit]


async def get_company_documents(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> list[TICDocument] | None:
  """Every document the company has filed; `type == 'annualReport'` picks the annual reports."""
  return await tic_api_fetch(f"/companies/{company_id}/documents", purpose=purpose, subject=subject)


async def get_fiscal_years(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> list[TICFiscalYear] | None:
  return await tic_api_fetch(f"/companies/{company_id}/fiscal-years", purpose=purpose, subject=subject)


async def get_payrolls(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> TICPayrollSummary | None:
  """`payroll2` is the per-period breakdown, `payrolls` Skatteverket's older MOMS/AG totals."""
  return await tic_api_fetch(f"/companies/{company_id}/payrolls", purpose=purpose, subject=subject)


async def get_representatives(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> TICRepresentatives | None:
  """Board, CEO and auditor: `representativeInformation` (the board's counts) and `representatives` (the people)."""
  return await tic_api_fetch(f"/companies/{company_id}/representatives", purpose=purpose, subject=subject)


async def get_company_status(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> list[TICCompanyStatusEntry] | None:
  """Current and historical status entries (active, in liquidation, struck off)."""
  return await tic_api_fetch(f"/companies/{company_id}/status", purpose=purpose, subject=subject)


async def get_beneficial_owners(company_id: int, *, purpose: str | None = None, subject: str | None = None) -> list[TICBeneficialOwnerNotificationRaw] | None:
  """Bolagsverket's notifications of verklig huvudman (Lag 2017:631), current and historic."""
  return await tic_api_fetch(f"/companies/{company_id}/beneficial-owners", purpose=purpose, subject=subject)
