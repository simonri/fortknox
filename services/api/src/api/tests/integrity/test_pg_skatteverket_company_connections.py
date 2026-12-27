"""Port of tests/pg/skatteverket-company-connections.pg.test.ts (20260712092000_skatteverket_company_connections): the
CHECKs, one row per company and environment, and who reads and writes it.

Accounted's RLS is the company scope here (PLAN 4.2), so "exists with RLS enabled" keeps its scoped half. Its missing
INSERT and UPDATE policies left every write to connection-store.ts; one database role has no such refusal, so the last
case holds the code to it: connection_store is the only module that writes the table.
"""

import re
from pathlib import Path
from uuid import UUID, uuid4

import api
import pytest
from api.companies.scoping import company_scope
from api.models.base import CompanyScoped
from api.models.skatteverket import SkatteverketCompanyConnection
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROOT = Path(api.__file__).parent
WRITES = re.compile(
  r"""
  (?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?skatteverket_company_connections\b
  | \b(?:insert|update|delete)\(\s*SkatteverketCompanyConnection\b
  | (?<!class\ )\bSkatteverketCompanyConnection\(
  """,
  re.IGNORECASE | re.VERBOSE,
)


async def _seed_connection(session: AsyncSession, company_id: UUID, created_by: UUID) -> UUID:
  connection_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skatteverket_company_connections (id, company_id, environment, org_number, status, lasombud_status, created_by)
      VALUES (:id, :c, 'test', '165560000000', 'partial', 'granted', :u)
    """),
    {"id": connection_id, "c": company_id, "u": created_by},
  )
  return connection_id


class TestSchema:
  async def test_exists_and_is_company_scoped(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_class WHERE oid = to_regclass('public.skatteverket_company_connections')") == 1
    assert issubclass(SkatteverketCompanyConnection, CompanyScoped)

  @pytest.mark.parametrize(
    ("column", "values"),
    [
      ("environment", {"env": "staging", "status": "pending", "grant": "unknown"}),
      ("status", {"env": "test", "status": "weird", "grant": "unknown"}),
      ("lasombud_status", {"env": "test", "status": "pending", "grant": "maybe"}),
    ],
  )
  async def test_rejects_invalid_environment_status_and_grant_values(self, session: AsyncSession, column: str, values: dict[str, str]) -> None:
    seeded = await seed_company(session)
    async with refused(session, f"skatteverket_company_connections_{column}_check"):
      await session.execute(
        text("""
          INSERT INTO skatteverket_company_connections (company_id, environment, org_number, status, lasombud_status)
          VALUES (:c, :env, 'x', :status, :grant)
        """),
        {"c": seeded.company_id, **values},
      )

  async def test_one_row_per_company_and_environment(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _seed_connection(session, seeded.company_id, seeded.user_id)
    async with refused(session, "skatteverket_company_connections_company_id_environment_key"):
      await _seed_connection(session, seeded.company_id, seeded.user_id)

    # A different environment for the same company is fine.
    await session.execute(
      text("INSERT INTO skatteverket_company_connections (company_id, environment, org_number) VALUES (:c, 'production', '165560000000')"),
      {"c": seeded.company_id},
    )
    assert await scalar(session, "SELECT count(*) FROM skatteverket_company_connections WHERE company_id = :c", c=seeded.company_id) == 2


class TestAccess:
  async def test_members_read_their_own_companys_connection_and_other_companies_cannot(self, session: AsyncSession) -> None:
    owner, outsider = await seed_company(session), await seed_company(session)
    connection_id = await _seed_connection(session, owner.company_id, owner.user_id)
    query = select(SkatteverketCompanyConnection.id).where(SkatteverketCompanyConnection.company_id == owner.company_id)
    async with company_scope(session, owner.user_id, owner.company_id):
      assert (await session.scalars(query)).all() == [connection_id]
    for company_id in (outsider.company_id, owner.company_id):
      async with company_scope(session, outsider.user_id, company_id):
        assert (await session.scalars(query)).all() == []

  async def test_only_the_connection_store_writes_and_another_company_changes_nothing(self, session: AsyncSession) -> None:
    writers = {
      str(path.relative_to(ROOT))
      for path in ROOT.rglob("*.py")
      if path.relative_to(ROOT).parts[0] != "tests" and WRITES.search(path.read_text(encoding="utf-8"))
    }
    assert writers == {"skatteverket/connection_store.py"}

    owner, outsider = await seed_company(session), await seed_company(session)
    connection_id = await _seed_connection(session, owner.company_id, owner.user_id)
    async with company_scope(session, outsider.user_id, outsider.company_id):
      changed = await session.execute(
        update(SkatteverketCompanyConnection)
        .where(SkatteverketCompanyConnection.company_id == owner.company_id)
        .values(status="verified")
        .execution_options(synchronize_session=False)
      )
    assert changed.rowcount == 0  # type: ignore[attr-defined]
    assert await scalar(session, "SELECT status FROM skatteverket_company_connections WHERE id = :id", id=connection_id) == "partial"
