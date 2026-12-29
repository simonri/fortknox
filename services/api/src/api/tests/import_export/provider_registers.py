"""A provider migration driven record by record through api.migration_providers.service, for the ports of the
tests/pg/sql/provider-migration-*.sql scripts. The scripts ran as service_role: the server path without a user here."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from api.migration_providers import service as migration
from api.tests.fixtures.pg import Line, insert_company, insert_company_member, insert_lines, insert_user, scalar
from api.tests.import_export.arcim import insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class ProviderRegisters:
  """A company with a provider's consent and a completed SIE import, and its current job."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, consent_id: UUID) -> None:
    self.session = session
    self.company_id = company_id
    self.user_id = user_id
    self.consent_id = consent_id
    self.worker_id = uuid4()
    self.job: dict[str, Any] = {}

  @classmethod
  async def open(cls, session: AsyncSession, provider: str, org_number: str) -> "ProviderRegisters":
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, name="Migration test")
    await insert_company_member(session, company_id, user_id)
    consent_id = uuid4()
    await session.execute(
      text("INSERT INTO provider_consents (id, company_id, name, provider, org_number) VALUES (:id, :c, 'Migration test', :p, :o)"),
      {"id": consent_id, "c": company_id, "p": provider, "o": org_number},
    )
    await session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, :p, 'not-a-real-token')"), {"id": consent_id, "p": provider}
    )
    await session.execute(
      text("INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status) VALUES (:c, :u, 'test.se', md5(:hash), 4, 'completed')"),
      {"c": company_id, "u": user_id, "hash": str(company_id)},
    )
    return cls(session, company_id, user_id, consent_id)

  @property
  def lease(self) -> tuple[Any, UUID, int]:
    return self.job["id"], self.worker_id, self.job["attempt"]

  async def create(self, *resources: str, scope: dict[str, Any] | None = None) -> dict[str, Any]:
    return await migration.create_provider_migration_job(self.session, self.company_id, self.user_id, self.consent_id, list(resources), scope)

  async def claim(self) -> None:
    job = await migration.claim_provider_migration_job(self.session, self.worker_id, self.job["id"])
    assert job is not None
    self.job = job

  async def start(self, *resources: str, scope: dict[str, Any] | None = None) -> None:
    self.job = await self.create(*resources, scope=scope)
    await self.claim()

  async def retry(self) -> None:
    await migration.retry_provider_migration_job(self.session, self.job["id"], self.company_id, self.user_id)

  async def page(self, resource: str, source_ids: Sequence[str], *, page: int = 1, next_page: int | None = None) -> None:
    records = [{"source_id": source_id, "payload": "cipher", "payload_hash": "hash"} for source_id in source_ids]
    await migration.save_provider_migration_page(self.session, *self.lease, resource, page, records, next_page)

  async def chunk(self, source_id: str) -> Any:
    found = await self.session.execute(
      text("SELECT id, state, target_id, error_code, error_phase, receipt FROM migration_job_chunks WHERE job_id = :j AND source_id = :s"),
      {"j": self.job["id"], "s": source_id},
    )
    return found.one()

  async def records(self, records: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The records under their chunks' ids, given by source id."""
    return [{"id": str((await self.chunk(source_id)).id), **record} for source_id, record in records.items()]

  async def commit(self, records: dict[str, dict[str, Any]]) -> None:
    await migration.commit_provider_migration_records(self.session, *self.lease, await self.records(records))

  async def follow_up(self, records: dict[str, dict[str, Any]]) -> None:
    await migration.commit_provider_migration_followup(self.session, *self.lease, await self.records(records))

  async def advance(self, times: int = 1) -> None:
    for _ in range(times):
      await migration.advance_provider_migration_job(self.session, *self.lease)

  async def job_row(self) -> dict[str, Any]:
    found = await self.session.execute(text("SELECT * FROM migration_jobs WHERE id = :j"), {"j": self.job["id"]})
    return dict(found.mappings().one())

  async def counts(self, resource: str) -> dict[str, Any]:
    [found] = [counts for counts in await migration.provider_migration_counts(self.session, self.job["id"]) if counts["resource"] == resource]
    return found

  async def invoice(self, source_id: str, table: str = "invoices") -> dict[str, Any]:
    """The whole row the source record was imported to."""
    found = await self.session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": (await self.chunk(source_id)).target_id})
    return dict(found.mappings().one())

  async def state(self) -> str:
    return await scalar(self.session, "SELECT state FROM migration_jobs WHERE id = :j", j=self.job["id"])

  async def source_entry(
    self, period_id: UUID, number: int, series: str, day: date, source: tuple[str, int], lines: Sequence[Line], batch: tuple[UUID, int] | None = None
  ) -> UUID:
    """A draft verifikat naming the source voucher it came from; with `batch` (import, ordinal) as that SIE import wrote it."""
    import_id, ordinal = batch or (None, None)
    entry_id = await insert_row(
      self.session,
      "journal_entries",
      user_id=self.user_id,
      company_id=self.company_id,
      fiscal_period_id=period_id,
      voucher_number=number,
      voucher_series=series,
      entry_date=day,
      description=f"Source voucher {source[0]}{source[1]}",
      source_type="import" if batch else "manual",
      status="draft",
      source_voucher_series=source[0],
      source_voucher_number=source[1],
      import_batch_id=import_id,
      source_ordinal=ordinal,
      source_content_hash=uuid4().hex * 2 if batch else None,
    )
    await insert_lines(self.session, entry_id, lines)
    return entry_id

  async def ledger(self) -> list[tuple[Any, ...]]:
    """Every journal line of the company with its entry, to compare before and after."""
    found = await self.session.execute(
      text("""
        SELECT to_jsonb(e)::text, to_jsonb(l)::text FROM journal_entries e LEFT JOIN journal_entry_lines l ON l.journal_entry_id = e.id
         WHERE e.company_id = :c ORDER BY e.id, l.id
      """),
      {"c": self.company_id},
    )
    return [tuple(line) for line in found]

  async def count(self, table: str) -> int:
    return await scalar(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.company_id)

  async def mapped_to(self, resource: str, source_id: str) -> UUID | None:
    """What migration_source_records holds for the source record."""
    return await scalar(
      self.session,
      "SELECT target_id FROM migration_source_records WHERE company_id = :c AND resource = :r AND source_id = :s",
      c=self.company_id,
      r=resource,
      s=source_id,
    )
