"""The provider migration job RPCs the wizard's routes call (db_objects import_export, python_service), ported statement by
statement: create_provider_migration_job, retry_provider_migration_job, accept_provider_migration_job and
provider_migration_counts, with its helper provider_migration_stale_year_skips. The worker's RPCs (claim, save page, commit
records and follow-up, advance, release) are import_export.api.04's.

A RAISE is an RpcError and undoes the call's savepoint. The functions were granted to the service role only: the acting
member is an argument, checked against company_members here."""

from collections.abc import Sequence
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Table, func, null, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.import_export import MigrationJob
from api.parties.rpc import RpcError, as_rpc

_JOBS: Final[Table] = MigrationJob.__table__  # type: ignore[assignment]

_STALE_YEAR_SKIPS: Final = """
  SELECT s.id FROM migration_job_chunks s
   WHERE s.job_id = CAST(:job AS uuid) AND s.state = 'skipped' AND s.receipt ->> 'reason' = 'outsideFiscalYears'
     AND s.updated_at < (SELECT max(i.imported_at) FROM sie_imports i JOIN migration_jobs j ON j.company_id = i.company_id
                          WHERE j.id = CAST(:job AS uuid) AND i.status = 'completed')"""
"""provider_migration_stale_year_skips: the invoices declined as outside the imported years before more years were
imported. A retry judges them again."""


async def _require_writer(session: AsyncSession, company_id: Any, user_id: Any) -> None:
  member = await session.execute(
    text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role IN ('owner', 'admin', 'member')"),
    {"c": str(company_id), "u": str(user_id)},
  )
  if member.first() is None:
    raise RpcError("MIGRATION_WRITE_FORBIDDEN")


def _uuid(value: Any) -> UUID:
  return value if isinstance(value, UUID) else UUID(str(value))


async def _locked_job(session: AsyncSession, *where: Any) -> dict[str, Any] | None:
  row = (await session.execute(select(_JOBS).where(*where).with_for_update())).mappings().one_or_none()
  return dict(row) if row is not None else None


async def _write_job(session: AsyncSession, job_id: Any, **values: Any) -> dict[str, Any]:
  return dict((await session.execute(update(_JOBS).where(_JOBS.c.id == job_id).values(**values).returning(_JOBS))).mappings().one())


@as_rpc
async def create_provider_migration_job(
  session: AsyncSession, company_id: Any, user_id: Any, consent_id: Any, resources: Sequence[str], scope: dict[str, Any] | None
) -> dict[str, Any]:
  """The queued migration_jobs row, or the company's open one taken over by a renewed consent of the same source, registers
  and scope. Another open job refuses: MIGRATION_ALREADY_ACTIVE."""
  await _require_writer(session, company_id, user_id)
  consent = (
    (
      await session.execute(
        text(
          """SELECT c.id, c.provider,
                    -- Org identity survives OAuth reconnects. A provider account without an org number is keyed on its tenant
                    -- id, never on the short-lived consent.
                    (SELECT COALESCE(NULLIF(regexp_replace(c.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''))
                       FROM provider_consent_tokens t WHERE t.consent_id = c.id) AS account_key
               FROM provider_consents c WHERE c.id = CAST(:consent AS uuid) AND c.company_id = CAST(:c AS uuid) AND c.status IN (0, 1)"""
        ),
        {"consent": str(consent_id), "c": str(company_id)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if consent is None:
    # SELECT ... INTO STRICT on no row.
    raise RpcError("query returned no rows", "P0002")
  if consent["account_key"] is None:
    raise RpcError("MIGRATION_SOURCE_IDENTITY_MISSING")
  imported = await session.execute(
    text("SELECT 1 FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND status = 'completed' LIMIT 1"), {"c": str(company_id)}
  )
  if imported.first() is None:
    raise RpcError("PROVIDER_SIE_IMPORT_REQUIRED")
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('provider-migration:' || :c, 0))"), {"c": str(company_id)})

  job = await _locked_job(session, _JOBS.c.company_id == _uuid(company_id), _JOBS.c.state != "completed")
  if job is not None:
    same_source = job["provider"] == consent["provider"] and job["account_key"] == consent["account_key"]
    if not same_source or job["resources"] != list(resources) or job["fiscal_year_scope"] != scope:
      raise RpcError("MIGRATION_ALREADY_ACTIVE")
    return await _write_job(session, job["id"], consent_id=consent["id"], user_id=_uuid(user_id))
  created = _JOBS.insert().values(
    company_id=_uuid(company_id),
    user_id=_uuid(user_id),
    consent_id=consent["id"],
    provider=consent["provider"],
    account_key=consent["account_key"],
    resources=list(resources),
    fiscal_year_scope=null() if scope is None else scope,
  )
  return dict((await session.execute(created.returning(_JOBS))).mappings().one())


@as_rpc
async def retry_provider_migration_job(session: AsyncSession, job_id: Any, company_id: Any, user_id: Any) -> None:
  """Queue a stopped job again. Only the failed records go back to work, each to the phase it failed in, with their last
  code kept in the receipt: the same code after the retry means it changed nothing for that record. So do the invoices
  declined before more years were imported, for the import phase to judge again."""
  await _require_writer(session, company_id, user_id)
  job = await _locked_job(session, _JOBS.c.id == _uuid(job_id), _JOBS.c.company_id == _uuid(company_id))
  if job is None:
    raise RpcError("query returned no rows", "P0002")
  if job["state"] not in ("needs_attention", "retry_wait"):
    return
  params = {"job": str(job["id"])}
  await session.execute(
    text(
      """UPDATE migration_job_chunks
            SET state = CASE error_phase WHEN 'link' THEN 'imported' WHEN 'reconcile' THEN 'linked' WHEN 'settle' THEN 'planned' ELSE 'pending' END,
                receipt = receipt || jsonb_build_object('previous_error_code', error_code), error_code = NULL, error_phase = NULL
          WHERE job_id = CAST(:job AS uuid) AND state = 'needs_attention'"""
    ),
    params,
  )
  await session.execute(
    text(f"UPDATE migration_job_chunks SET state = 'pending', receipt = '{{}}'::jsonb WHERE job_id = CAST(:job AS uuid) AND id IN ({_STALE_YEAR_SKIPS})"),
    params,
  )
  await _write_job(
    session,
    job["id"],
    user_id=_uuid(user_id),
    state="queued",
    phase="discover" if job["phase"] == "discover" else "import",
    worker_id=None,
    lease_until=None,
    next_attempt_at=None,
    failures=0,
    error_code=None,
  )


@as_rpc
async def accept_provider_migration_job(session: AsyncSession, job_id: Any, company_id: Any, user_id: Any) -> dict[str, Any]:
  """Finish a job whose every record has an outcome, with the records that still need attention left as they are. A repeated
  acceptance (a lost response, a second click) gets the job back."""
  await _require_writer(session, company_id, user_id)
  job = await _locked_job(session, _JOBS.c.id == _uuid(job_id), _JOBS.c.company_id == _uuid(company_id))
  if job is None:
    raise RpcError("MIGRATION_JOB_NOT_FOUND")
  if job["state"] == "completed":
    return job
  if job["phase"] != "completed" or job["state"] != "needs_attention":
    raise RpcError("MIGRATION_NOT_ACCEPTABLE")
  return await _write_job(
    session,
    job["id"],
    state="completed",
    review_accepted_at=func.clock_timestamp(),
    review_accepted_by=_uuid(user_id),
    worker_id=None,
    lease_until=None,
    next_attempt_at=None,
    error_code=None,
  )


@as_rpc
async def provider_migration_counts(session: AsyncSession, job_id: Any) -> list[dict[str, Any]]:
  """The job's counts per register. A credit note is unlinked when it named no invoice at all (flagged at import) or named
  one the link phase could not resolve: read from the invoice row, not a flag. 'imported' means the link phase has not run
  yet, so such a row is not unlinked, it is not yet paired."""
  names_invoice = "c.resource = 'salesInvoices' AND c.target_id IS NOT NULL AND jsonb_typeof(c.receipt -> 'link' -> 'creditedInvoiceRef') = 'object'"
  paired = "EXISTS (SELECT 1 FROM invoices i WHERE i.id = c.target_id AND i.company_id = c.company_id AND i.credited_invoice_id IS NOT NULL)"
  counts = await session.execute(
    text(
      f"""SELECT c.resource, count(*) AS total, count(*) FILTER (WHERE c.target_id IS NOT NULL) AS imported,
                 count(*) FILTER (WHERE c.state = 'done') AS completed, count(*) FILTER (WHERE c.state = 'skipped') AS skipped,
                 count(*) FILTER (WHERE c.state = 'needs_attention') AS needs_attention,
                 count(*) FILTER (WHERE c.state IN ('pending', 'imported', 'linked', 'planned')) AS pending,
                 count(*) FILTER (WHERE c.receipt -> 'warnings' ->> 'fxUnresolved' = 'true') AS fx_unresolved,
                 count(*) FILTER (WHERE c.receipt -> 'warnings' ->> 'vatUnresolved' = 'true') AS vat_unresolved,
                 count(*) FILTER (WHERE c.receipt -> 'warnings' ->> 'creditNoteUnlinked' = 'true'
                   OR ({names_invoice} AND c.state <> 'imported' AND NOT {paired})) AS credit_notes_unlinked,
                 count(*) FILTER (WHERE {names_invoice} AND {paired}) AS credit_notes_linked,
                 count(*) FILTER (WHERE c.id IN ({_STALE_YEAR_SKIPS})) AS outside_years_stale
            FROM migration_job_chunks c WHERE c.job_id = CAST(:job AS uuid) GROUP BY c.resource"""
    ),
    {"job": str(job_id)},
  )
  return [dict(row) for row in counts.mappings()]
