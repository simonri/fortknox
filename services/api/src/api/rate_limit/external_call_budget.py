"""Port of the `reserve_external_call` RPC (20261029200000_external_call_budget.sql, db_objects disposition
python_service): the shared budget for paid upstream calls (TIC company lookups), called by company_lookup's
lib/tic-budget/budget.ts.

A reservation increments the cycle total (purpose `_total`), the purpose and, with a subject cap, the subject's
Stockholm day, refusing with the scope of the first cap it passes. A refusal leaves every counter as it was: the
increments run in a savepoint that is rolled back, as the RPC's EXCEPTION block undid them. The row locks the upserts
take serialize concurrent reservations, so exactly the cap is granted. Accounted let only the service role execute it;
Fortknox has no client roles (PLAN 4.1 step 4), the API is its only caller.
"""

from datetime import date
from typing import Literal, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type BudgetScope = Literal["total", "purpose", "subject"]


class ExternalCallReservation(TypedDict):
  ok: bool
  scope: NotRequired[BudgetScope]
  total_calls: NotRequired[int]
  purpose_calls: NotRequired[int | None]
  subject_calls: NotRequired[int | None]


class ExternalCallBudgetError(Exception):
  """A RAISE of the RPC: its message and SQLSTATE."""

  def __init__(self, message: str, code: str) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.sqlstate = code


class _Refused(Exception):
  def __init__(self, scope: BudgetScope) -> None:
    super().__init__(scope)
    self.scope: BudgetScope = scope


_BUMP_BUDGET = text("""
  INSERT INTO public.external_call_budget (provider, cycle_start, purpose, calls)
  VALUES (:provider, :cycle_start, :purpose, 1)
  ON CONFLICT (provider, cycle_start, purpose)
  DO UPDATE SET calls = external_call_budget.calls + 1, updated_at = now()
  RETURNING calls
""")

_BUMP_SUBJECT_DAY = text("""
  INSERT INTO public.external_call_subject_daily (provider, purpose, subject, day, calls)
  VALUES (:provider, :purpose, :subject, (now() AT TIME ZONE 'Europe/Stockholm')::date, 1)
  ON CONFLICT (provider, purpose, subject, day)
  DO UPDATE SET calls = external_call_subject_daily.calls + 1, updated_at = now()
  RETURNING calls
""")


async def reserve_external_call(
  session: AsyncSession,
  provider: str,
  cycle_start: date,
  purpose: str | None,
  purpose_cap: int | None,
  total_cap: int | None,
  subject: str | None = None,
  subject_day_cap: int | None = None,
) -> ExternalCallReservation:
  if purpose is None or purpose == "_total":
    raise ExternalCallBudgetError(f"reserve_external_call: purpose {'<NULL>' if purpose is None else purpose} is reserved", "22023")
  if total_cap is None:
    raise ExternalCallBudgetError("reserve_external_call: p_total_cap is required", "22023")

  subject_calls: int | None = None
  try:
    async with session.begin_nested():
      total_calls: int = await session.scalar(_BUMP_BUDGET, {"provider": provider, "cycle_start": cycle_start, "purpose": "_total"})
      if total_calls > total_cap:
        raise _Refused("total")

      purpose_calls: int = await session.scalar(_BUMP_BUDGET, {"provider": provider, "cycle_start": cycle_start, "purpose": purpose})
      if purpose_cap is not None and purpose_calls > purpose_cap:
        raise _Refused("purpose")

      if subject is not None and subject_day_cap is not None:
        subject_calls = await session.scalar(_BUMP_SUBJECT_DAY, {"provider": provider, "purpose": purpose, "subject": subject})
        if subject_calls is not None and subject_calls > subject_day_cap:
          raise _Refused("subject")
  except _Refused as refused:
    return {"ok": False, "scope": refused.scope}

  return {"ok": True, "total_calls": total_calls, "purpose_calls": purpose_calls, "subject_calls": subject_calls}
