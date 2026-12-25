"""Provider migration services. Stubs for the parts other modules need before import_export is ported (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class RetryOptions:
  max_attempts: int | None = None
  initial_delay_ms: int | None = None
  max_delay_ms: int | None = None
  backoff_multiplier: float | None = None
  should_retry: Callable[[Exception, int], bool] | None = None
  get_delay_ms: Callable[[Exception, int], int | None] | None = None


async def with_retry[T](fn: Callable[[], Awaitable[T]], options: RetryOptions | None = None) -> T:
  """Retry `fn` with exponential backoff, each delay through the execution budget."""
  raise PortStub("src/lib/providers/retry.ts:withRetry")


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
  max_requests: int
  window_ms: int


class TokenBucketRateLimiter:
  """Token bucket per provider and connection (Redis-backed, in-memory fallback); `acquire(connection_key)` waits
  for a token."""

  def __init__(self, config: RateLimitConfig, prefix: str | None = None) -> None:
    raise PortStub("src/lib/providers/rate-limiter.ts:TokenBucketRateLimiter")

  async def acquire(self, connection_key: str) -> None:
    raise PortStub("src/lib/providers/rate-limiter.ts:TokenBucketRateLimiter.acquire")


class FortnoxClient:
  """The Fortnox API client (rate limited, retried, every request inside the execution budget)."""

  def __init__(self) -> None:
    raise PortStub("src/lib/providers/fortnox/client.ts:FortnoxClient")

  async def get(self, access_token: str, path: str) -> Any:
    raise PortStub("src/lib/providers/fortnox/client.ts:FortnoxClient.get")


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


async def create_provider_migration_job(
  session: Any, company_id: Any, user_id: Any, consent_id: Any, resources: list[str], scope: dict[str, Any] | None
) -> dict[str, Any]:
  """The `create_provider_migration_job(p_company_id, p_user_id, p_consent_id, p_resources, p_scope)` RPC (db_objects:
  import_export, python_service): the queued migration_jobs row. Stub (PLAN 4.10), needed by parties.tests.01."""
  raise PortStub("function:create_provider_migration_job")


async def resolve_provider_migration_party(session: Any, job_id: Any, resource: str, source_id: str, row: dict[str, Any]) -> Any:
  """The `resolve_provider_migration_party(p_job_id, p_resource, p_source_id, p_row)` helper of
  commit_provider_migration_records (db_objects: import_export, python_service): the id of the customer or supplier card
  the source record lands on, adopting a card of the same party_org_key. Stub (PLAN 4.10), needed by platform.tests.09
  (tests/pg/org-number-key)."""
  raise PortStub("function:resolve_provider_migration_party")


async def claim_provider_migration_job(session: Any, worker_id: Any, job_id: Any = None) -> dict[str, Any]:
  """The `claim_provider_migration_job(p_worker_id, p_job_id)` RPC (db_objects: import_export, python_service): the
  claimed migration_jobs row with its new attempt. Stub (PLAN 4.10), needed by parties.tests.01."""
  raise PortStub("function:claim_provider_migration_job")


async def save_provider_migration_page(
  session: Any, job_id: Any, worker_id: Any, attempt: int, resource: str, page: int, records: list[dict[str, Any]], next_page: int | None
) -> None:
  """The `save_provider_migration_page(p_job_id, p_worker_id, p_attempt, p_resource, p_page, p_records, p_next_page)`
  RPC (db_objects: import_export, python_service): one fetched page of source records as migration_job_chunks. Stub
  (PLAN 4.10), needed by parties.tests.01."""
  raise PortStub("function:save_provider_migration_page")


async def commit_provider_migration_records(session: Any, job_id: Any, worker_id: Any, attempt: int, records: list[dict[str, Any]]) -> None:
  """The `commit_provider_migration_records(p_job_id, p_worker_id, p_attempt, p_records)` RPC (db_objects:
  import_export, python_service): write the mapped rows of claimed chunks. Stub (PLAN 4.10), needed by
  parties.tests.01."""
  raise PortStub("function:commit_provider_migration_records")


async def advance_provider_migration_job(session: Any, job_id: Any, worker_id: Any, attempt: int) -> None:
  """The `advance_provider_migration_job(p_job_id, p_worker_id, p_attempt)` RPC (db_objects: import_export,
  python_service): move the job to its next phase. Stub (PLAN 4.10), needed by parties.tests.01."""
  raise PortStub("function:advance_provider_migration_job")


async def commit_provider_migration_followup(session: Any, job_id: Any, worker_id: Any, attempt: int, records: list[dict[str, Any]]) -> None:
  """The `commit_provider_migration_followup(p_job_id, p_worker_id, p_attempt, p_records)` RPC (db_objects:
  import_export, python_service): record the voucher follow-up (link or settlement) of committed chunks. Stub (PLAN
  4.10), needed by parties.tests.01."""
  raise PortStub("function:commit_provider_migration_followup")


async def provider_migration_counts(session: Any, job_id: Any) -> dict[str, Any] | None:
  """The `provider_migration_counts(p_job_id)` RPC (db_objects: import_export, python_service): the job's per-resource
  counts, including credit_notes_unlinked / credit_notes_linked derived from the migrated invoice rows (#2789); None
  for a job the caller cannot see. Stub (PLAN 4.10), needed by invoicing.tests.01."""
  raise PortStub("function:provider_migration_counts")


def classify_customer(row: Any) -> str:
  """src/lib/import/shared/classify.ts classifyCustomer: the customer_type an imported register row gets from its
  org and VAT numbers. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/import/shared/classify.ts:classifyCustomer")


async def import_skattekonto_file(ctx: Any, file: Any, *, dry_run: bool = False) -> Any:
  """src/lib/import/skattekonto-file/import-file.ts importSkattekontoFile: import a skattekonto CSV, refused with
  SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH when its header names another company. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/import/skattekonto-file/import-file.ts:importSkattekontoFile")


async def run_provider_migration_worker() -> dict[str, Any]:
  """One slice of the durable migration jobs: `{jobs, batches, ...}`."""
  raise PortStub("src/extensions/general/arcim-migration/lib/migration-job-worker.ts:runProviderMigrationWorker")


async def run_invoice_completion(session: AsyncSession, deadline: int) -> dict[str, Any]:
  """Complete the migrated customer invoices missing their lines, until `deadline` (epoch ms)."""
  raise PortStub("src/extensions/general/arcim-migration/lib/invoice-completion-worker.ts:runInvoiceCompletion")


async def run_bokio_supplier_completion(session: AsyncSession, deadline: int) -> list[dict[str, Any]]:
  """Complete Bokio's migrated supplier invoices, until `deadline` (epoch ms)."""
  raise PortStub("src/extensions/general/arcim-migration/lib/complete-bokio-supplier-invoices.ts:runBokioSupplierCompletion")
