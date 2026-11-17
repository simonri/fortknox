"""Fiscal-year reset (issue #1883): guarded hard-delete of ALL vouchers in one OPEN fiscal year (port of
lib/core/bookkeeping/fiscal-year-reset.ts, ported early by bookkeeping.api.01).

A thin typed wrapper: the heavy lifting and every guard live in the reset_fiscal_year and
get_fiscal_year_reset_eligibility services (Accounted's RPCs, api.bookkeeping.service). Documents are detached,
never deleted (BFL 7 kap).
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service


@dataclass(frozen=True, slots=True)
class FiscalYearResetOutcome:
  ok: bool
  deleted: int = 0
  detached_documents: int = 0
  period_name: str = ""
  code: str | None = None
  blockers: list[dict[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class FiscalYearResetEligibilityOutcome:
  ok: bool
  eligibility: dict[str, Any] | None = None
  code: str | None = None


async def get_fiscal_year_reset_eligibility(session: AsyncSession, company_id: UUID, period_id: str) -> FiscalYearResetEligibilityOutcome:
  """Owner/admin-only eligibility preview, on the caller's session (the RPC reads the acting user from it). The
  execution rechecks every condition; this answer is informational only."""
  try:
    async with session.begin_nested():
      result = await service.get_fiscal_year_reset_eligibility(session, company_id, UUID(period_id))
  except (DBAPIError, ValueError):
    return FiscalYearResetEligibilityOutcome(ok=False, code="FISCAL_YEAR_RESET_FAILED")

  if not (result or {}).get("ok"):
    return FiscalYearResetEligibilityOutcome(ok=False, code=(result or {}).get("code") or "FISCAL_YEAR_RESET_FAILED")

  return FiscalYearResetEligibilityOutcome(
    ok=True,
    eligibility={
      "eligible": result.get("eligible") is True,
      "blockers": result.get("blockers") or [],
      "period": result.get("period"),
      "counts": result.get("counts") or {"vouchers": 0, "documents_to_detach": 0},
      "next_period": result.get("next_period"),
    },
  )


async def reset_fiscal_year(session: AsyncSession, company_id: UUID, period_id: str, user_id: UUID, confirmed_name: str) -> FiscalYearResetOutcome:
  """Execute the reset, passing the authorising user explicitly. `confirmed_name` must restate the year's label
  exactly (typed confirmation, verified again inside the service)."""
  try:
    async with session.begin_nested():
      result = await service.reset_fiscal_year(session, company_id, UUID(period_id), confirmed_name, user_id)
  except (DBAPIError, ValueError):
    return FiscalYearResetOutcome(ok=False, code="FISCAL_YEAR_RESET_FAILED")

  if not (result or {}).get("ok"):
    return FiscalYearResetOutcome(ok=False, code=(result or {}).get("code") or "FISCAL_YEAR_RESET_FAILED", blockers=(result or {}).get("blockers"))

  return FiscalYearResetOutcome(
    ok=True,
    deleted=result.get("deleted") or 0,
    detached_documents=result.get("detached_documents") or 0,
    period_name=result.get("period_name") or "",
  )
