"""Port of src/extensions/general/skatteverket/__tests__/skattekonto-file-imports.pg.test.ts: skattekonto_file_imports
stay with their company and outlive their importer, and the provenance columns of skattekonto_transactions
(20260817120000).

RLS for a session is the CompanyScoped hook for reads, updates and deletes and the kept aa_enforce_company_writer_role
trigger for writes into another company (PLAN 4.2). The INSERT policy's `user_id = auth.uid()` (an import in someone
else's name) has no RLS to live in: it is the door's, import_export's import_skattekonto_file, which records the caller;
that case is needs_stub.
"""

import base64
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.logger import create_logger
from api.companies.scoping import company_scope
from api.migration_providers.service import import_skattekonto_file
from api.models.tax import SkattekontoFileImport
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_file_import(session: AsyncSession, company_id: UUID, user_id: UUID, file_hash: str | None = None, variant: str = "csv") -> UUID:
  import_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skattekonto_file_imports (id, company_id, user_id, filename, file_hash, file_variant)
      VALUES (:id, :c, :u, 'Kontoutdrag.csv', :hash, :variant)
    """),
    {"id": import_id, "c": company_id, "u": user_id, "hash": file_hash or uuid4().hex, "variant": variant},
  )
  return import_id


async def insert_transaction(session: AsyncSession, company_id: UUID, **values: Any) -> UUID:
  row = {
    "id": uuid4(),
    "company_id": company_id,
    "dedup_key": f"id:{uuid4()}",
    "transaktionsdatum": date(2026, 4, 15),
    "transaktionstext": "Test",
    "belopp_skatteverket": -100,
    "status": "booked",
    **values,
  }
  await session.execute(
    text(f"INSERT INTO skattekonto_transactions ({', '.join(row)}) VALUES ({', '.join(f':{column}' for column in row)})"),
    row,
  )
  return row["id"]


class TestTenancyAndConstraints:
  async def test_a_user_only_sees_import_records_for_their_own_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_file_import(session, a.company_id, a.user_id)
    await insert_file_import(session, b.company_id, b.user_id)
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(select(SkattekontoFileImport.company_id))).scalars().all() == [a.company_id]

  async def test_blocks_inserting_an_import_record_into_another_tenant(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    async with company_scope(session, a.user_id, a.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert_file_import(session, b.company_id, a.user_id)
      assert await insert_file_import(session, a.company_id, a.user_id)
    assert refusal.sqlstate == "42501"

  async def test_an_update_or_delete_reaches_only_the_companys_own_records(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    own = await insert_file_import(session, a.company_id, a.user_id)
    other = await insert_file_import(session, b.company_id, b.user_id)
    async with company_scope(session, a.user_id, a.company_id):
      updated = await session.execute(update(SkattekontoFileImport).values(status="completed").execution_options(synchronize_session=False))
      assert updated.rowcount == 1  # type: ignore[attr-defined]
      async with refused(session, "row-level security"):
        await session.execute(text("UPDATE skattekonto_file_imports SET company_id = :b WHERE id = :id"), {"b": b.company_id, "id": own})
      await session.execute(delete(SkattekontoFileImport).execution_options(synchronize_session=False))
    rows = await session.execute(text("SELECT id, status FROM skattekonto_file_imports WHERE id IN (:own, :other)"), {"own": own, "other": other})
    assert [tuple(row) for row in rows] == [(other, "pending")]

  @pytest.mark.needs_stub("api.migration_providers.service.import_skattekonto_file")
  async def test_records_the_caller_as_the_importer(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    colleague = await insert_user(session)
    await insert_company_member(session, a.company_id, colleague, "member")
    content = "2024-01-12;Debiterad preliminärskatt;-8000;-8000\n2024-01-14;Inbetalning bokförd 240113;8000;0\n"
    async with company_scope(session, colleague, a.company_id):
      ctx = OperationContext(session=session, company_id=a.company_id, user_id=colleague, log=create_logger("test"))
      outcome = await import_skattekonto_file(ctx, {"filename": "kontoutdrag.skv", "content_base64": base64.b64encode(content.encode()).decode()})
    assert outcome.ok
    assert await scalar(session, "SELECT user_id FROM skattekonto_file_imports WHERE company_id = :c", c=a.company_id) == colleague

  async def test_keeps_the_import_record_with_user_id_null_when_the_importer_is_deleted(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    importer = await insert_user(session)
    import_id = await insert_file_import(session, a.company_id, importer)
    await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": importer})
    rows = (await session.execute(text("SELECT user_id FROM skattekonto_file_imports WHERE id = :id"), {"id": import_id})).all()
    assert [tuple(row) for row in rows] == [(None,)]

  async def test_enforces_unique_company_id_file_hash_but_allows_the_same_hash_across_tenants(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_file_import(session, a.company_id, a.user_id, "same-hash")
    async with refused(session, "skattekonto_file_imports_company_id_file_hash_key"):
      await insert_file_import(session, a.company_id, a.user_id, "same-hash")
    assert await insert_file_import(session, b.company_id, b.user_id, "same-hash")

  async def test_rejects_unknown_file_variants(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "check constraint"):
      await insert_file_import(session, a.company_id, a.user_id, variant="xlsx")


class TestProvenanceColumns:
  async def test_defaults_source_to_api_and_rejects_unknown_sources(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    row_id = await insert_transaction(session, a.company_id)
    assert await scalar(session, "SELECT source FROM skattekonto_transactions WHERE id = :id", id=row_id) == "api"
    async with refused(session, "check constraint"):
      await insert_transaction(session, a.company_id, source="smoke_signals")

  async def test_nulls_file_import_id_when_the_import_record_is_deleted_keeping_the_row(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    import_id = await insert_file_import(session, a.company_id, a.user_id)
    row_id = await insert_transaction(session, a.company_id, source="file_import", file_import_id=import_id)
    await session.execute(text("DELETE FROM skattekonto_file_imports WHERE id = :id"), {"id": import_id})
    rows = (await session.execute(text("SELECT file_import_id, source FROM skattekonto_transactions WHERE id = :id"), {"id": row_id})).all()
    assert [tuple(row) for row in rows] == [(None, "file_import")]
