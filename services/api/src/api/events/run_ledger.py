"""The cron_runs ledger (port of src/lib/cron/run-ledger.ts, events.api.03).

Stub (PLAN 4.10): events owns the port; with_cron_context's run ledger (platform.delta.03) needs it.
"""

from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

LEDGER_CLOSE_BUDGET_MS = 4_000
# The largest summary the ledger keeps (JSON text length).
MAX_SUMMARY_BYTES = 4_000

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
  """Open the run's row: the run, or None when the ledger is not available. Stub: None, what the TS answers without a
  ledger client (startCronRun never throws: the run goes on either way), so every cron runs unrecorded until
  events.api.03 ports the writer."""
  return None


async def finish_cron_run(run: CronRun | None, finish: CronRunFinish, session: AsyncSession | None = None, wait_ms: int = LEDGER_CLOSE_BUDGET_MS) -> None:
  """Close the run's row. A run the ledger never opened (None) has nothing to close, as in the TS."""
  if run is None:
    return
  raise PortStub("src/lib/cron/run-ledger.ts:finishCronRun")
