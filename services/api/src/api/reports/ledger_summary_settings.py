"""The function-level `SET lock_timeout = '2s'` and `SET work_mem = '256MB'` of the ledger summaries' build and compaction RPCs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SET = text("SELECT set_config('lock_timeout', :lock_timeout, true), set_config('work_mem', :work_mem, true)")


@asynccontextmanager
async def summary_settings(session: AsyncSession, *, work_mem: str | None = None) -> AsyncIterator[None]:
  """Set for the block, and back to the transaction's own after it. A failed block leaves an aborted transaction, whose rollback
  resets them."""
  before = (await session.execute(text("SELECT current_setting('lock_timeout') AS lock_timeout, current_setting('work_mem') AS work_mem"))).one()
  await session.execute(_SET, {"lock_timeout": "2s", "work_mem": work_mem or before.work_mem})
  yield
  await session.execute(_SET, {"lock_timeout": before.lock_timeout, "work_mem": before.work_mem})
