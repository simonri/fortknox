"""A provider migration with its suppliers and supplier invoices fetched, for the suites that commit supplier
invoices through commit_provider_migration_records (import_export's stubs)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from api.migration_providers.service import (
  advance_provider_migration_job,
  claim_provider_migration_job,
  commit_provider_migration_followup,
  commit_provider_migration_records,
  create_provider_migration_job,
  save_provider_migration_page,
)
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SUPPLIER_SOURCE_ID = "sup-1"


@dataclass(frozen=True)
class ProviderImport:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  party: dict[str, Any]
  job_id: UUID
  worker_id: UUID
  attempt: int

  async def chunk(self, source_id: str) -> Any:
    found = await self.session.execute(
      text("SELECT id, state, target_id, error_code, receipt FROM migration_job_chunks WHERE job_id = :j AND source_id = :s"),
      {"j": self.job_id, "s": source_id},
    )
    return found.one()

  async def commit(self, source_id: str, row: dict[str, Any], *, items: Sequence[dict[str, Any]] = (), link: dict[str, Any] | None = None) -> Any:
    """Commit one mapped supplier invoice; answers its chunk."""
    record = {"id": str((await self.chunk(source_id)).id), "party_source_id": SUPPLIER_SOURCE_ID, "party": self.party, "row": row, "items": list(items)}
    if link is not None:
      record["link"] = link
    await commit_provider_migration_records(self.session, self.job_id, self.worker_id, self.attempt, [record])
    return await self.chunk(source_id)

  async def advance(self) -> None:
    """On to the job's next phase: import, link, reconcile, settle."""
    await advance_provider_migration_job(self.session, self.job_id, self.worker_id, self.attempt)

  async def follow_up(self, source_id: str, **record: Any) -> None:
    """The current phase's work on one supplier invoice."""
    records = [{"id": str((await self.chunk(source_id)).id), **record}]
    await commit_provider_migration_followup(self.session, self.job_id, self.worker_id, self.attempt, records)

  async def forget(self, source_id: str) -> None:
    """The chunk is pending again and its source map gone."""
    await self.session.execute(
      text("DELETE FROM migration_source_records WHERE company_id = :c AND resource = 'supplierInvoices' AND source_id = :s"),
      {"c": self.company_id, "s": source_id},
    )
    await self.session.execute(
      text("UPDATE migration_job_chunks SET state = 'pending', target_id = NULL, receipt = '{}' WHERE job_id = :j AND source_id = :s"),
      {"j": self.job_id, "s": source_id},
    )

  async def mapped_to(self, source_id: str) -> UUID | None:
    """The invoice migration_source_records holds for the source record."""
    return await scalar(
      self.session,
      "SELECT target_id FROM migration_source_records WHERE company_id = :c AND resource = 'supplierInvoices' AND source_id = :s",
      c=self.company_id,
      s=source_id,
    )

  async def supplier_id(self) -> UUID:
    supplier_id = (await self.chunk(SUPPLIER_SOURCE_ID)).target_id
    assert supplier_id is not None, "fixture: supplier was not imported"
    return supplier_id

  async def invoices(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM supplier_invoices WHERE company_id = :c", c=self.company_id)


async def start_provider_import(session: AsyncSession, provider: str, party: dict[str, Any], source_ids: list[str]) -> ProviderImport:
  """A claimed job with the supplier committed and one pending chunk per supplier invoice."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="Provider import test")
  await insert_company_member(session, company_id, user_id)
  consent_id, worker_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, provider, org_number, status) VALUES (:id, :c, 'Provider import test', :p, '556000-0004', 1)"),
    {"id": consent_id, "c": company_id, "p": provider},
  )
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, :p, 'not-a-real-token')"), {"id": consent_id, "p": provider}
  )
  await session.execute(
    text("""
      INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:c, :u, 'test.se', md5(CAST(:hash AS text)), 4, 'completed')
    """),
    {"c": company_id, "u": user_id, "hash": str(company_id)},
  )
  await create_provider_migration_job(session, company_id, user_id, consent_id, ["suppliers", "supplierInvoices"], None)
  job_id = await scalar(session, "SELECT id FROM migration_jobs WHERE company_id = :c", c=company_id)
  attempt = (await claim_provider_migration_job(session, worker_id, job_id))["attempt"]
  for resource, ids in (("suppliers", [SUPPLIER_SOURCE_ID]), ("supplierInvoices", source_ids)):
    page = [{"source_id": source_id, "payload": "c", "payload_hash": "h"} for source_id in ids]
    await save_provider_migration_page(session, job_id, worker_id, attempt, resource, 1, page, None)
  started = ProviderImport(session, company_id, user_id, party, job_id, worker_id, attempt)
  supplier = {"id": str((await started.chunk(SUPPLIER_SOURCE_ID)).id), "row": party}
  await commit_provider_migration_records(session, job_id, worker_id, attempt, [supplier])
  await started.supplier_id()
  return started
