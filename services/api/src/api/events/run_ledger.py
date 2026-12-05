"""The cron_runs ledger (port of src/lib/cron/run-ledger.ts, events.api.03).

Stub (PLAN 4.10): events owns the port; with_cron_context's run ledger (platform.delta.03) needs it.
"""

from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

LEDGER_CLOSE_BUDGET_MS = 4_000

CronRunOutcome = Literal["ok", "failed"]


class CronRunStart(TypedDict):
  # The scheduled path: the key the schedule is known by.
  path: str
  # The wrapper's operation name, e.g. cron.payment_order_status.
  operation: str
  limit_ms: int | None
  request_id: str


@dataclass
class CronRun:
  """A run the ledger knows about: the id its row has, or will have once the start lands."""

  id: str
  start: CronRunStart


class CronRunFinish(TypedDict):
  status: CronRunOutcome
  http_status: int | None
  duration_ms: int
  summary: NotRequired[Any]
  error: NotRequired[str | None]


async def start_cron_run(start: CronRunStart, session: AsyncSession | None = None) -> CronRun | None:
  raise PortStub("src/lib/cron/run-ledger.ts:startCronRun")


async def finish_cron_run(run: CronRun | None, finish: CronRunFinish, session: AsyncSession | None = None, wait_ms: int = LEDGER_CLOSE_BUDGET_MS) -> None:
  raise PortStub("src/lib/cron/run-ledger.ts:finishCronRun")
