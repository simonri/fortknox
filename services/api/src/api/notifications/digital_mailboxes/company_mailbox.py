"""Whether a company already has a company mailbox at Kivra, asked before it connects Kivra for receiving (port of
src/lib/digital-mailboxes/company-mailbox.ts). Kivra's company match answers which of the VAT numbers sent are companies with a
mailbox; the match is made under the tenant key in KIVRA_MATCH_TENANT_KEY.

`unknown` is the answer whenever the question cannot be put or answered (no tenant key, Kivra not carried, no usable
organisationsnummer, a sole trader, a failed or slow call), and the callers then show what they showed before the question existed.

An answer is kept per company (in Redis when the deployment has one, else this process), so loading the list again does not ask Kivra
again, and a company's calls to Kivra are capped per hour on top of that."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import rate_limit_http
from api.common.invariants.org_number import is_legal_person_org_number
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.notifications.digital_mailboxes import connect, providers
from api.settings import settings

log = create_logger("digital-mailbox-company-match")

type CompanyMailboxMatch = Literal["has", "none", "unknown"]

# How long an answer is kept, in seconds: a mailbox that is there stays there, one that is missing may be created the same afternoon, and
# a call that failed is not repeated at once.
_KEEP_SECONDS: dict[CompanyMailboxMatch, int] = {"has": 6 * 60 * 60, "none": 10 * 60, "unknown": 5 * 60}
# The most calls to Kivra one company can cause in an hour, whatever the kept answers do.
_MAX_CALLS_PER_HOUR = 12
_KEPT_PREFIX = "kivra-company-mailbox:"

_kept_in_process: dict[str, tuple[CompanyMailboxMatch, float]] = {}
_asking: dict[str, asyncio.Task[CompanyMailboxMatch]] = {}


def _now() -> float:
  return time.time()


async def _kept_answer(company_id: str) -> CompanyMailboxMatch | None:
  """The answer kept for the company, or None when none is kept or it has run out."""
  kept = _kept_in_process.get(company_id)
  if kept:
    if kept[1] > _now():
      return kept[0]
    del _kept_in_process[company_id]
  redis = rate_limit_http.get_redis()
  if redis is None:
    return None
  try:
    value = await redis.get(f"{_KEPT_PREFIX}{company_id}")
  except Exception as err:
    log.warn("kept company match answer could not be read", {"error": error_message(err)})
    return None
  return value if value in _KEEP_SECONDS else None


async def _keep_answer(company_id: str, answer: CompanyMailboxMatch) -> None:
  seconds = _KEEP_SECONDS[answer]
  _kept_in_process[company_id] = (answer, _now() + seconds)
  redis = rate_limit_http.get_redis()
  if redis is None:
    return
  try:
    await redis.set(f"{_KEPT_PREFIX}{company_id}", answer, ex=seconds)
  except Exception as err:
    log.warn("company match answer could not be kept", {"error": error_message(err)})


async def _kept_or_asked(company_id: str, ask: Callable[[], Awaitable[CompanyMailboxMatch]]) -> CompanyMailboxMatch:
  """The kept answer, or one call of `ask` whose answer is then kept. Calls for the same company that arrive while one is out share its
  answer, and a company past its hourly cap gets unknown without a call."""
  kept = await _kept_answer(company_id)
  if kept:
    return kept

  async def call() -> CompanyMailboxMatch:
    try:
      allowed = await rate_limit_http.check_rate_limit(
        prefix="kivra-company-match", identifier=company_id, max_requests=_MAX_CALLS_PER_HOUR, window_ms=60 * 60 * 1000
      )
      answer: CompanyMailboxMatch = await ask() if allowed.ok else "unknown"
      await _keep_answer(company_id, answer)
      return answer
    finally:
      _asking.pop(company_id, None)

  if company_id not in _asking:
    _asking[company_id] = asyncio.create_task(call())
  # Shielded: a caller that is cancelled does not cancel the call the others wait for.
  return await asyncio.shield(_asking[company_id])


def reset_kept_company_mailbox_answers() -> None:
  """Forgets every answer kept in this process. For tests."""
  _kept_in_process.clear()
  _asking.clear()


def read_kivra_match_tenant_key() -> str | None:
  """The tenant key the company match is made under; None while the setting is empty."""
  return js_trim(settings.KIVRA_MATCH_TENANT_KEY) or None


async def kivra_company_mailbox_match(kivra: dict[str, Any] | None, tenant_key: str | None, org_number: str | None) -> CompanyMailboxMatch:
  """One company match for the organisationsnummer: has, none, or unknown when it cannot be asked or answered."""
  sender = (kivra or {}).get("sender")
  if not tenant_key or not sender or not is_legal_person_org_number(org_number):
    return "unknown"
  try:
    return "has" if await sender.has_company_mailbox(tenant_key, org_number) else "none"
  except Exception as err:
    log.warn("kivra company match failed", {"error": error_message(err)})
    return "unknown"


async def kivra_company_mailbox_for_company(session: AsyncSession, company_id: UUID, connection: dict[str, Any] | None) -> CompanyMailboxMatch | None:
  """The answer for the active company while it has not connected Kivra for receiving; None when the question is moot (`connection`, its
  Kivra summary, is active or waits for the activation) or Kivra is not open to the company, in which case nothing is asked of the
  provider. At most one provider call per call of this function, and none while an answer for the company is kept."""
  if connection and connection["receive_state"] in ("active", "pending"):
    return None
  if not providers.digital_mailbox_availability(company_id)["kivra"]["receive"]:
    return None
  tenant_key = read_kivra_match_tenant_key()
  if not tenant_key:
    return "unknown"
  try:
    async with session.begin_nested():
      identity = await connect.load_company_identity(session, company_id)
  except Exception as err:
    log.warn("company identity read failed", {"error": error_message(err)})
    return "unknown"
  # The demo company never reaches a provider.
  if not identity or identity["isSandbox"]:
    return "unknown"
  # What can never be asked is answered here, so nothing is kept or counted for it.
  kivra = providers.get_digital_mailbox_providers().get("kivra")
  org_number = identity["orgNumber"]
  if not (kivra or {}).get("sender") or not is_legal_person_org_number(org_number):
    return "unknown"
  return await _kept_or_asked(str(company_id), lambda: kivra_company_mailbox_match(kivra, tenant_key, org_number))
