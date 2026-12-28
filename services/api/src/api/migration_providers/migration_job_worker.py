"""The provider migration job worker (src/extensions/general/arcim-migration/lib/migration-job-worker.ts), started early
with the deadline its phases and the Bokio completion share (import_export.api.02) and failure_code
(import_export.api.03). The worker itself is import_export.api.04's."""

import asyncio
import re
import time
from collections.abc import Awaitable

from api.common.execution_budget import ExecutionBudgetExceeded
from api.migration_providers.provider_client import ConsentNotFoundError
from api.migration_providers.provider_errors import ConsentResolutionError, classify_provider_error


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


def failure_code(error: BaseException) -> str:
  """failureCode: the code a failed run or record is stored with. The worker's own deadline is a deferral, never a provider
  failure."""
  if isinstance(error, ExecutionBudgetExceeded | MigrationDeadlineError):
    return "MIGRATION_DEADLINE"
  # A connection that is gone or has no usable token asks for a reconnect; a retry would meet the same answer.
  if isinstance(error, ConsentNotFoundError) or (isinstance(error, ConsentResolutionError) and error.status in (401, 403, 404)):
    return "PROVIDER_AUTH_EXPIRED"
  classified = classify_provider_error(error)
  if classified:
    return classified
  known = re.search(r"(?:MIGRATION|PROVIDER|PERSONNUMMER)_[A-Z_]+", str(error))
  return known.group() if known else "MIGRATION_RETRY"
