"""The central TIC Lens call budget (port of src/lib/tic-budget/budget.ts).

The contract is a fixed number of Lens calls per quota cycle (3,000; the cycle resets on the 22nd). Every Lens call reserves one unit first
through reserve_external_call, which checks a per-purpose cap and the total cap and increments in one transaction, so concurrent processes
never pass the last unit twice.

Onboarding's org-number lookup has priority: every other purpose stops at the total minus a reserve, so a busy month of profile fetches
never leaves a new customer without the prefill. A refused reservation surfaces as TIC's own rate-limit error, so every caller takes the
degrade path it already has.

A database error fails OPEN with a warning: the budget is a guard on spend, not an auth boundary, and TIC's own quota is still the backstop.
A definite deny fails CLOSED."""

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final, Literal, get_args

from sqlalchemy.exc import DBAPIError

from api.accounts.ops import db_message, sqlstate
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.db.postgres import AsyncSessionMaker
from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.company_lookup.tic_budget.sessions import tic_budget_sessions
from api.rate_limit.external_call_budget import BudgetScope, reserve_external_call
from api.settings import settings

log = create_logger("tic-budget")

TIC_PROVIDER: Final = "tic"

# Why a Lens call is made. Threaded from the caller; 'other' when unknown.
TicCallPurpose = Literal["onboarding_lookup", "composer", "refresh", "mcp_lookup", "profile", "other"]
TIC_CALL_PURPOSES: Final[tuple[TicCallPurpose, ...]] = get_args(TicCallPurpose)


def to_tic_call_purpose(value: Any) -> TicCallPurpose:
  return next((purpose for purpose in TIC_CALL_PURPOSES if purpose == value), "other")


def _int_setting(name: str, fallback: int) -> int:
  raw: str = getattr(settings, name)
  if not js_trim(raw):
    return fallback
  value = js_to_number(raw)
  return math.floor(value) if math.isfinite(value) and value >= 0 else fallback


# Purposes with priority: they may spend the reserve the others leave free.
_PRIORITY_PURPOSES: Final = frozenset[TicCallPurpose]({"onboarding_lookup"})

# Default caps per purpose for a 3,000-call cycle. Onboarding lookup has no purpose cap (it is bounded by the total). The rest add up to the
# total minus the onboarding reserve (2,500), so the reserve is never eaten.
_DEFAULT_PURPOSE_CAPS: Final[dict[TicCallPurpose, int]] = {"composer": 1200, "refresh": 600, "mcp_lookup": 300, "profile": 200, "other": 200}


@dataclass(frozen=True, slots=True)
class TicBudgetCaps:
  total: int
  onboarding_reserve: int
  # None = no purpose cap (bounded by the total only).
  purpose: dict[TicCallPurpose, int | None]
  mcp_lookup_per_key_daily: int
  cycle_reset_day: int


def tic_budget_caps() -> TicBudgetCaps:
  total = _int_setting("TIC_MONTHLY_CALL_BUDGET", 3000)
  purpose: dict[TicCallPurpose, int | None] = {"onboarding_lookup": None}
  for name, fallback in _DEFAULT_PURPOSE_CAPS.items():
    purpose[name] = _int_setting(f"TIC_BUDGET_CAP_{name.upper()}", fallback)
  return TicBudgetCaps(
    total=total,
    onboarding_reserve=min(_int_setting("TIC_BUDGET_ONBOARDING_RESERVE", 500), total),
    purpose=purpose,
    mcp_lookup_per_key_daily=_int_setting("TIC_MCP_LOOKUP_DAILY_PER_KEY", 20),
    # Day 29-31 does not exist in every month; clamp so every month has a reset.
    cycle_reset_day=min(max(_int_setting("TIC_BUDGET_CYCLE_DAY", 22), 1), 28),
  )


def tic_cycle_start(now: datetime | None = None, reset_day: int | None = None) -> str:
  """First day (YYYY-MM-DD, Stockholm calendar) of the quota cycle `now` falls in: this month's reset day once it has come, else last
  month's."""
  day = tic_budget_caps().cycle_reset_day if reset_day is None else reset_day
  today = today_iso_stockholm(now)
  this_month_reset = f"{today[:8]}{day:02d}"
  return this_month_reset if int(today[8:10]) >= day else add_months_iso(this_month_reset, -1)


def tic_total_cap_for(purpose: TicCallPurpose, caps: TicBudgetCaps | None = None) -> int:
  """The total a purpose may spend up to: the whole cycle for a priority purpose; the rest stop short of the reserve."""
  caps = caps or tic_budget_caps()
  return caps.total if purpose in _PRIORITY_PURPOSES else caps.total - caps.onboarding_reserve


@dataclass(frozen=True, slots=True)
class TicReservation:
  ok: bool
  # The budget could not be asked, so the call was let through.
  failed_open: bool = False
  # Which cap refused.
  scope: BudgetScope | None = None


# Postgres codes for "the table is not there yet" (undefined_function, undefined_table).
_MISSING_CODES: Final = frozenset({"42883", "42P01"})


async def reserve_tic_call(
  *, purpose: str | None = None, subject: str | None = None, sessions: AsyncSessionMaker | None = None, now: datetime | None = None
) -> TicReservation:
  """Reserve one Lens call for `purpose`. `subject` is who spends (an API key id), for the daily cap only mcp_lookup has. Not ok only on a
  definite deny; no database or any error answers ok (failed_open) after a warning."""
  maker = sessions or tic_budget_sessions()
  if maker is None:
    return TicReservation(ok=True, failed_open=True)

  charged = to_tic_call_purpose(purpose)
  caps = tic_budget_caps()
  subject_cap = caps.mcp_lookup_per_key_daily if charged == "mcp_lookup" and subject else None
  try:
    async with maker() as session:
      answer = await reserve_external_call(
        session,
        TIC_PROVIDER,
        date.fromisoformat(tic_cycle_start(now, caps.cycle_reset_day)),
        charged,
        caps.purpose[charged],
        tic_total_cap_for(charged, caps),
        None if subject_cap is None else subject,
        subject_cap,
      )
      await session.commit()
  except DBAPIError as error:
    code = sqlstate(error)
    log.warn(
      "tic budget rpc missing, call allowed (fail open)" if code in _MISSING_CODES else "tic budget rpc failed, call allowed (fail open)",
      {"code": code, "message": db_message(error), "purpose": charged},
    )
    return TicReservation(ok=True, failed_open=True)
  except Exception as error:
    log.warn("tic budget rpc threw, call allowed (fail open)", {"message": str(error), "purpose": charged})
    return TicReservation(ok=True, failed_open=True)
  if not answer["ok"]:
    scope = answer.get("scope", "total")
    log.warn("tic budget exhausted, call refused", {"purpose": charged, "scope": scope})
    return TicReservation(ok=False, scope=scope)
  return TicReservation(ok=True)
