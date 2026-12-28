"""Provider migration services: the migration job RPCs and the worker's entry, and stubs for the parts other modules need before
import_export is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from api.common.db import DBContext, db_context
from api.common.port_stub import PortStub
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
  "provider_migration_counts",
  "release_provider_migration_job",
  "resolve_provider_migration_party",
  "retry_provider_migration_job",
  "save_provider_migration_page",
  "skip_provider_migration_resource",
]


async def get_company_migration_reset_eligibility(session: Any, company_id: Any) -> dict[str, Any]:
  """The `get_company_migration_reset_eligibility(p_company_id)` RPC (db_objects: import_export, python_service): the
  owner-only, fail-closed eligibility preview, `{ok: true, eligibility}` or `{ok: false, code, details}`."""
  raise PortStub("function:get_company_migration_reset_eligibility")


async def reset_company_for_migration(
  session: Any, company_id: Any, *, confirmed_name: str, reason: str, confirm_no_filed_declarations: bool, confirm_retained_archive: bool
) -> dict[str, Any]:
  """The `reset_company_for_migration(...)` RPC (db_objects: import_export, python_service): archives the source
  company and creates a clean replacement atomically. `{ok: true, reset_id, source_company_id,
  replacement_company_id, archived_at, counts}` or `{ok: false, code, details}`."""
  raise PortStub("function:reset_company_for_migration")


async def support_reset_company_for_migration(
  session: Any, company_id: Any, owner_user_id: Any, *, confirmed_name: str, case_ref: str, support_actor: str, reason: str
) -> dict[str, Any]:
  """The `support_reset_company_for_migration(...)` function (db_objects: import_export; service role only, no TS
  caller): runs reset_company_for_migration as the company owner with the 90-day window and locked-period blockers
  lifted for that one company (app.migration_reset_support_company), the reason recording "Support (<case>, <who>):
  <reason>". `{ok: false, code: COMPANY_RESET_SUPPORT_CASE_REQUIRED | COMPANY_RESET_FORBIDDEN}` or the reset's result
  with `support_case`. Stub (PLAN 4.10), needed by platform.schema.05: its body calls the Python-ported reset."""
  raise PortStub("function:support_reset_company_for_migration")


async def compute_prior_opening_balances(session: Any, company_id: Any, period_start: str, dimensions: dict[str, str] | None = None) -> list[dict[str, Any]]:
  """The `compute_prior_opening_balances(p_company_id, p_period_start, p_dimensions)` RPC (db_objects: import_export,
  python_service): the opening balance lines {account_number, debit, credit} derived from the periods before
  `period_start`, for the lines carrying every given dimension (company level, with the untransferred result, when
  none is given). Raises on failure."""
  raise PortStub("function:compute_prior_opening_balances")


async def import_skattekonto_file(ctx: Any, file: Any, *, dry_run: bool = False) -> Any:
  """src/lib/import/skattekonto-file/import-file.ts importSkattekontoFile: import a skattekonto CSV, refused with
  SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH when its header names another company. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/import/skattekonto-file/import-file.ts:importSkattekontoFile")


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
