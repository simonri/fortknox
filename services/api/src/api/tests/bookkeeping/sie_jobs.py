"""The SIE job protocol the import worker runs (start, claim, save chunk, seal, import_sie_chunk), as the pg suites of
tests/pg/sie-import-commit-actor and sie-job-stop-taken-source-voucher drive it: api.sie.service's RPC ports, on a
company of two accounts. The calls run without a signed-in user, the TS's service role."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from api.sie import service as sie
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FISCAL_YEAR = {"start": "2026-01-01", "end": "2026-12-31"}


def job_manifest(**extra: Any) -> dict[str, Any]:
  return {
    "input": {"filename": "synthetic.se", "options": {}, "mappings": [], "fiscalYear": FISCAL_YEAR},
    "file_storage_path": "synthetic.se",
    **extra,
  }


@dataclass(slots=True)
class SieJob:
  """One worker and the job it runs."""

  session: AsyncSession
  s: Seeded
  accounts: tuple[UUID, UUID]
  worker: UUID
  id: UUID
  attempt: int = 0

  async def start(self, file_hash: str, manifest: dict[str, Any]) -> dict[str, Any]:
    row = await sie.start_sie_import_job(self.session, self.s.company_id, self.s.user_id, self.s.fiscal_period_id, "synthetic.se", file_hash, manifest)
    self.id = row["id"]
    return row

  async def claim(self) -> dict[str, Any] | None:
    return await sie.claim_sie_import_job(self.session, self.worker, self.id)

  async def claimed(self) -> int:
    row = await self.claim()
    assert row is not None
    assert str(row["id"]) == str(self.id)
    self.attempt = row["job_attempt"]
    return self.attempt

  def voucher(self, ordinal: int, series: str, number: int) -> dict[str, Any]:
    return {
      "sourceId": f"{series}{number}",
      "sourceOrdinal": ordinal,
      "sieImportId": str(self.id),
      "series": series,
      "date": "2026-02-01",
      "description": "Synthetic voucher",
      "sourceSeries": series,
      "sourceNumber": number,
      "sourceType": "import",
      "lines": [
        {"account_number": "1930", "account_id": str(self.accounts[0]), "debit_amount": 100, "credit_amount": 0, "dimensions": {}},
        {"account_number": "3001", "account_id": str(self.accounts[1]), "debit_amount": 0, "credit_amount": 100, "dimensions": {}},
      ],
    }

  async def prepare(self, chunks: Sequence[list[dict[str, Any]]], manifest: dict[str, Any]) -> None:
    """The chunks prepared and sealed: the job is in its vouchers phase with nothing booked."""
    for n, chunk in enumerate(chunks):
      await sie.save_sie_import_chunk(self.session, self.s.company_id, self.id, self.worker, self.attempt, "vouchers", n, chunk)
    await sie.seal_sie_import_preparation(self.session, self.s.company_id, self.id, self.worker, self.attempt, manifest, len(chunks))

  async def commit_chunk(self, chunk: int) -> dict[str, Any]:
    result = await sie.import_sie_chunk(self.session, self.s.company_id, str(self.id), str(self.worker), self.attempt, "vouchers", chunk)
    assert result is not None
    return result


async def seed_sie_job(session: AsyncSession) -> SieJob:
  s = await seed_company(session)
  accounts = (uuid4(), uuid4())
  for account_id, number, account_type, account_class, balance in (
    (accounts[0], "1930", "asset", 1, "debit"),
    (accounts[1], "3001", "revenue", 3, "credit"),
  ):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (id, company_id, user_id, account_number, account_name, account_type, account_class, normal_balance)
        VALUES (:id, :c, :u, :number, 'Synthetic account', :type, :class, :balance)
      """),
      {"id": account_id, "c": s.company_id, "u": s.user_id, "number": number, "type": account_type, "class": account_class, "balance": balance},
    )
  return SieJob(session, s, accounts, worker=uuid4(), id=uuid4())
