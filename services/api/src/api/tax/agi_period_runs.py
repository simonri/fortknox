"""The salary runs of an AGI redovisningsperiod (src/lib/deadlines/agi-period-runs.ts, crm#1768): which run statuses
count, the other live runs paid out in a run's payout month, and the refusal details naming them.
AGI_ELIGIBLE_RUN_STATUSES is the real value (RULINGS 1), the functions are stubs (PLAN 4.10), both for salary.delta.05
(api.salary.agi.generate_declaration)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# The salary_runs statuses an AGI may be generated from.
AGI_ELIGIBLE_RUN_STATUSES: tuple[str, ...] = ("review", "approved", "paid", "booked", "corrected")


@dataclass(frozen=True, slots=True)
class OtherRunsRead:
  """`{ ok: true, runs } | { ok: false, error }`: `error` is None when the read succeeded. Each run carries id, status,
  period_year, period_month, payment_date (ISO) and corrects_run_id."""

  runs: list[dict[str, Any]] = field(default_factory=list)
  error: Any = None


async def read_other_runs_paid_in_period(
  session: AsyncSession, company_id: Any, *, period_year: int, period_month: int, run: Mapping[str, Any]
) -> OtherRunsRead:
  """readOtherRunsPaidInPeriod: the other live runs (eligible, not corrected) paid out in the run's AGI period, earliest
  payment first. The run itself, the run it corrects and its own correction are left out."""
  raise PortStub("src/lib/deadlines/agi-period-runs.ts:readOtherRunsPaidInPeriod")


def agi_period_conflict_details(
  *, period_year: int, period_month: int, runs: Sequence[Mapping[str, Any]], explain: Callable[[str, str], str]
) -> dict[str, Any]:
  """agiPeriodConflictDetails: the details of a refusal over at least one other live run: period, other_salary_run_id,
  other_run_period, other_runs and the Swedish message from `explain(the runs named, the period)`."""
  raise PortStub("src/lib/deadlines/agi-period-runs.ts:agiPeriodConflictDetails")
