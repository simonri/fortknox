"""The provider migration job worker (src/extensions/general/arcim-migration/lib/migration-job-worker.ts). Started early
by import_export.api.02 with the deadline its phases and the Bokio completion share; the worker is import_export.api.04's."""

import asyncio
import time
from collections.abc import Awaitable


class MigrationDeadlineError(Exception):
  """The clock of a phase ran out: a deferral, not a failure."""

  def __init__(self) -> None:
    super().__init__("MIGRATION_DEADLINE")


async def within_migration_deadline[T](work: Awaitable[T], deadline: float) -> T:
  """withinMigrationDeadline: `work` bounded by `deadline` (epoch ms) and cancelled when it runs out. An uncertain
  transaction is safe to replay."""
  try:
    async with asyncio.timeout(max(0.0, deadline / 1000 - time.time())) as clock:
      return await work
  except TimeoutError:
    if clock.expired():
      raise MigrationDeadlineError from None
    raise
