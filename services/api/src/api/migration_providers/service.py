"""Provider migration services: the migration job RPCs, the migration reset of a company and the worker's
entry, and what the earlier years carry into a year."""

from typing import Any
from uuid import UUID

from api.common.db import DBContext, db_context
from api.migration_providers.company_reset import get_company_migration_reset_eligibility, reset_company_for_migration, support_reset_company_for_migration
from api.migration_providers.migration_job_rpc import (
  adopt_provider_migration_invoice_party,
  advance_provider_migration_job,
  claim_provider_migration_job,
  commit_provider_migration_followup,
  commit_provider_migration_records,
  commit_provider_migration_source_rate_links,
  release_provider_migration_job,
  resolve_provider_migration_party,
  save_provider_migration_page,
  skip_provider_migration_resource,
)
from api.migration_providers.migration_jobs import (
  accept_provider_migration_job,
  create_provider_migration_job,
  provider_migration_counts,
  retry_provider_migration_job,
)

__all__ = [
  "accept_provider_migration_job",
  "adopt_provider_migration_invoice_party",
  "advance_provider_migration_job",
  "claim_provider_migration_job",
  "commit_provider_migration_followup",
  "commit_provider_migration_records",
  "commit_provider_migration_source_rate_links",
  "create_provider_migration_job",
  "get_company_migration_reset_eligibility",
  "provider_migration_counts",
  "release_provider_migration_job",
  "reset_company_for_migration",
  "resolve_provider_migration_party",
  "retry_provider_migration_job",
  "save_provider_migration_page",
  "skip_provider_migration_resource",
  "support_reset_company_for_migration",
]


async def compute_prior_opening_balances(session: Any, company_id: Any, period_start: str, dimensions: dict[str, str] | None = None) -> list[dict[str, Any]]:
  """The `compute_prior_opening_balances(p_company_id, p_period_start, p_dimensions)` RPC (db_objects: import_export,
  python_service): the opening balance lines {account_number, debit, credit} derived from the periods before
  `period_start`, for the lines carrying every given dimension (company level, with the untransferred result, when
  none is given). Raises on failure."""
  from api.migration_providers.prior_opening_balances import compute_prior_opening_balances as port

  return await port(session, company_id, period_start, dimensions)


RUN_WORKER_ACTOR = "migration_providers.run_job"


async def run_provider_migration_worker(*, job_id: str | None = None) -> dict[str, int]:
  """One slice of the durable migration jobs, of `job_id` alone when given: `{jobs, batches}`. The run has a session of its
  own, on which every step commits."""
  from api.migration_providers import migration_job_worker
  from api.worker import AsyncSessionMaker

  with db_context(DBContext(actor_type="cron", actor_label="provider-migration-worker")):
    async with AsyncSessionMaker() as session:
      return await migration_job_worker.run_provider_migration_worker(session, job_id=job_id)


def run_provider_migration_worker_after_commit(job_id: UUID | str) -> None:
  """The TS's after(() => runProviderMigrationWorker({jobId})): a worker job sent once the request has committed. The
  minute cron picks up a job whose nudge is lost."""
  from api.worker import enqueue_job

  enqueue_job(RUN_WORKER_ACTOR, str(job_id))
