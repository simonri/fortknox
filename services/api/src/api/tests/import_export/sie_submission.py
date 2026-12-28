"""An SIE file handed over on real Postgres, for the suites of submitSIEJob."""

from typing import Any

import pytest_asyncio
from api.settings import settings
from api.sie import service
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.import_export.sie_files import mapping
from pytest import MonkeyPatch
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OPTIONS: dict[str, Any] = {"filename": "ledger.se", "createFiscalPeriod": False, "importOpeningBalances": False, "importTransactions": True}
MAPPINGS = [mapping("1930", "1930"), mapping("3001", "3001")]


class Submitter:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.s = session, seeded

  async def __call__(self, content: str, mappings: list[dict[str, Any]] | None = None, **options: Any) -> dict[str, Any]:
    chosen = MAPPINGS if mappings is None else mappings
    return await service.submit_sie_job(self.session, self.s.company_id, self.s.user_id, content, chosen, {**OPTIONS, **options})

  async def imports(self) -> int:
    counted = await self.session.execute(text("SELECT count(*) FROM sie_imports WHERE company_id = :c"), {"c": self.s.company_id})
    return counted.scalar_one()


@pytest_asyncio.fixture
async def submit(session: AsyncSession, monkeypatch: MonkeyPatch, parser: None) -> Submitter:
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  return Submitter(session, await seed_company(session))


async def submit_untouched(content: str, mappings: list[dict[str, Any]] | None = None, **options: Any) -> dict[str, Any]:
  """A submission whose database and storage must never be reached: any use of the session fails the test."""
  given: Any = object()
  return await service.submit_sie_job(given, given, given, content, MAPPINGS if mappings is None else mappings, {**OPTIONS, **options})
