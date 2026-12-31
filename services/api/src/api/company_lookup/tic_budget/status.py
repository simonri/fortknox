"""The ops read of the TIC budget (port of src/lib/tic-budget/status.ts): TIC's own count (the free health endpoint, which costs no Lens
call) next to ours. Their difference is spend this application did not make: another client of the proxy, or a code path that bypasses the
budget. That gap is the number to watch. The keys are the wire's."""

import asyncio
import json
import math
from datetime import date, datetime
from typing import Any, Final, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.dates import add_months_iso
from api.common.db.postgres import AsyncSessionMaker
from api.common.js_error import error_message
from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.company_lookup.tic_budget.budget import (
  TIC_CALL_PURPOSES,
  TIC_PROVIDER,
  TicBudgetCaps,
  TicCallPurpose,
  tic_budget_caps,
  tic_cycle_start,
  tic_total_cap_for,
)
from api.company_lookup.tic_budget.proxy import tic_proxy_headers
from api.company_lookup.tic_budget.repository import ExternalCallBudgetRepository
from api.company_lookup.tic_budget.sessions import tic_budget_sessions
from api.settings import settings

log = create_logger("tic-budget.status")

HEALTH_TIMEOUT_MS: Final = 5_000


class TicUpstreamLimits(TypedDict):
  rateLimit: int | float | None
  rateLimitRemaining: int | float | None
  rateLimitReset: str | int | float | None


class TicLocalCounters(TypedDict):
  total: int
  byPurpose: dict[TicCallPurpose, int]


class TicCapsJson(TypedDict):
  total: int
  onboardingReserve: int
  purpose: dict[TicCallPurpose, int | None]
  mcpLookupPerKeyDaily: int
  cycleResetDay: int


class TicBudgetStatus(TypedDict):
  configured: bool
  cycleStart: str
  caps: TicCapsJson
  local: TicLocalCounters | None
  upstream: TicUpstreamLimits | None
  # Calls TIC counted that we did not (upstream used minus local total), when both are known.
  unattributed: int | float | None


class TicPurposeSpent(TypedDict):
  spent: bool
  # The day the next quota cycle starts (YYYY-MM-DD).
  resumesOn: str


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def _number_or_none(value: Any) -> int | float | None:
  if isinstance(value, str) and js_trim(value):
    value = js_to_number(value)
  return value if _is_number(value) and math.isfinite(value) else None


async def read_tic_upstream_limits() -> TicUpstreamLimits | None:
  """TIC's count from `/free/health` through the proxy. None when unconfigured or unreachable."""
  if not settings.TIC_API_PROXY_URL:
    return None
  try:
    response = await fetch_module.fetch(
      f"{settings.TIC_API_PROXY_URL}?endpoint=%2Ffree%2Fhealth",
      {"headers": tic_proxy_headers(), "signal": AbortSignal.timeout(HEALTH_TIMEOUT_MS)},
    )
    if not response.is_success:
      await response.aclose()
      return None
    body = json.loads(await response.aread())
  except Exception as error:
    log.warn("tic health read failed", {"message": error_message(error)})
    return None
  if not body and not isinstance(body, dict | list):
    return None
  # An answer of another shape is a reachable TIC that states no limits.
  answer = body if isinstance(body, dict) else {}
  nested = answer.get("limits")
  limits = nested if isinstance(nested, dict) else {} if isinstance(nested, list) else answer
  reset = limits.get("rateLimitReset")
  return {
    "rateLimit": _number_or_none(limits.get("rateLimit")),
    "rateLimitRemaining": _number_or_none(limits.get("rateLimitRemaining")),
    "rateLimitReset": reset if isinstance(reset, str) or _is_number(reset) else None,
  }


async def read_tic_local_counters(session: AsyncSession, cycle_start: str) -> TicLocalCounters | None:
  """The calls the budget counted in the cycle. None when they cannot be read."""
  counters = await ExternalCallBudgetRepository(session, TIC_PROVIDER).calls_by_purpose(date.fromisoformat(cycle_start))
  if counters is None:
    return None
  return {"total": counters.get("_total", 0), "byPurpose": {purpose: counters.get(purpose, 0) for purpose in TIC_CALL_PURPOSES}}


async def read_tic_purpose_spent(purpose: TicCallPurpose, sessions: AsyncSessionMaker | None = None, now: datetime | None = None) -> TicPurposeSpent | None:
  """Whether `purpose` has spent what this quota cycle allows it, from our own counters (no Lens call). None when they cannot be read: the
  caller then claims nothing about the budget."""
  maker = sessions or tic_budget_sessions()
  if maker is None:
    return None
  caps = tic_budget_caps()
  cycle_start = tic_cycle_start(now, caps.cycle_reset_day)
  try:
    async with maker() as session:
      local = await read_tic_local_counters(session, cycle_start)
  except Exception as error:
    log.warn("tic budget counters read threw", {"message": error_message(error)})
    return None
  if local is None:
    return None
  purpose_cap = caps.purpose[purpose]
  spent = local["total"] >= tic_total_cap_for(purpose, caps) or (purpose_cap is not None and local["byPurpose"][purpose] >= purpose_cap)
  return {"spent": spent, "resumesOn": add_months_iso(cycle_start, 1)}


def _caps_json(caps: TicBudgetCaps) -> TicCapsJson:
  return {
    "total": caps.total,
    "onboardingReserve": caps.onboarding_reserve,
    "purpose": caps.purpose,
    "mcpLookupPerKeyDaily": caps.mcp_lookup_per_key_daily,
    "cycleResetDay": caps.cycle_reset_day,
  }


async def read_tic_budget_status(session: AsyncSession, now: datetime | None = None) -> TicBudgetStatus:
  caps = tic_budget_caps()
  cycle_start = tic_cycle_start(now, caps.cycle_reset_day)
  local, upstream = await asyncio.gather(read_tic_local_counters(session, cycle_start), read_tic_upstream_limits())
  used = None
  if upstream is not None and upstream["rateLimit"] is not None and upstream["rateLimitRemaining"] is not None:
    used = upstream["rateLimit"] - upstream["rateLimitRemaining"]
  return {
    "configured": bool(settings.TIC_API_PROXY_URL),
    "cycleStart": cycle_start,
    "caps": _caps_json(caps),
    "local": local,
    "upstream": upstream,
    "unattributed": used - local["total"] if used is not None and local is not None else None,
  }
