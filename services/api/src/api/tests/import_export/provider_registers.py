"""A provider migration driven record by record through api.migration_providers.service, for the ports of the
tests/pg/sql/provider-migration-*.sql scripts. The scripts ran as service_role: the server path without a user here."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

from api.migration_providers import service as migration
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar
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

  async def create(self, *resources: str) -> dict[str, Any]:
    return await migration.create_provider_migration_job(self.session, self.company_id, self.user_id, self.consent_id, list(resources), None)

  async def claim(self) -> None:
    job = await migration.claim_provider_migration_job(self.session, self.worker_id, self.job["id"])
    assert job is not None
    self.job = job

  async def start(self, *resources: str) -> None:
    self.job = await self.create(*resources)
    await self.claim()

  async def page(self, resource: str, source_ids: Sequence[str], *, page: int = 1, next_page: int | None = None) -> None:
    records = [{"source_id": source_id, "payload": "cipher", "payload_hash": "hash"} for source_id in source_ids]
    await migration.save_provider_migration_page(self.session, *self.lease, resource, page, records, next_page)

  async def chunk(self, source_id: str) -> Any:
    found = await self.session.execute(
      text("SELECT id, state, target_id, error_code, receipt FROM migration_job_chunks WHERE job_id = :j AND source_id = :s"),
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

  async def state(self) -> str:
    return await scalar(self.session, "SELECT state FROM migration_jobs WHERE id = :j", j=self.job["id"])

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
