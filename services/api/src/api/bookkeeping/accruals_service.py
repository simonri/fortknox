"""Periodisering (accrual schedule) service (lib/bookkeeping/accruals/service.ts). bookkeeping.api.02 ports it; the
functions the accrual routes call are typed stubs until then (DECISIONS 2026-11-16, bookkeeping.api.01): both post
verifikat through createJournalEntry, the engine of bookkeeping.api.05."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(slots=True)
class PostDueResult:
  posted: int = 0
  failed: int = 0
  skipped: int = 0
  errors: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DissolveResult:
  journal_entry_id: str
  amount: Decimal


async def post_due_installments(
  session: AsyncSession, company_id: UUID | str, *, user_id: UUID | None = None, schedule_id: str | None = None, today: str | None = None
) -> PostDueResult:
  """postDueInstallments: post every pending installment whose calendar month has begun (one verifikat each, CAS
  claimed pending→posted so a retry never double-books); one failure never blocks the rest. Cron runs fall back to
  each schedule's creator as the acting user."""
  raise PortStub("src/lib/bookkeeping/accruals/service.ts:postDueInstallments")


async def dissolve_schedule_now(session: AsyncSession, company_id: UUID, user_id: UUID, schedule_id: str, *, today: str | None = None) -> DissolveResult:
  """dissolveScheduleNow: book what remains on a schedule in one verifikat dated today (clamped by the lock date and
  posting floor) and complete the schedule. Raises AccrualScheduleNotFoundError, AccrualScheduleNotActiveError or
  AccrualNothingToDissolveError (api.bookkeeping.accruals_errors)."""
  raise PortStub("src/lib/bookkeeping/accruals/service.ts:dissolveScheduleNow")


def post_due_result_json(result: PostDueResult) -> dict[str, Any]:
  """The PostDueResult object as the routes answer it."""
  return {"posted": result.posted, "failed": result.failed, "skipped": result.skipped, "errors": result.errors}
