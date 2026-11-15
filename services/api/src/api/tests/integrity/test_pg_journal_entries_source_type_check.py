"""Port of src/lib/bookkeeping/__tests__/source-type-constraint.pg.test.ts.

Guards against drift between the request-schema source_type allowlist (JournalEntrySourceTypeSchema, ported in
api.common.api_schemas.enums) and the DB CHECK `journal_entries_source_type_check`. Accounted added it after
'inbox_item' was in the Zod schema but missing from the constraint, so every standalone "Bokför direkt" from the
document inbox failed with 23514.
"""

from typing import get_args
from uuid import uuid4

import pytest
from api.common.api_schemas.enums import JournalEntrySourceTypeSchema
from api.tests.fixtures.pg import insert_draft_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE_TYPES = get_args(JournalEntrySourceTypeSchema.__value__)


@pytest.mark.parametrize("source_type", SOURCE_TYPES)
async def test_accepts_source_type(session: AsyncSession, source_type: str) -> None:
  seeded = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, seeded, description=f"src={source_type}", source_type=source_type)
  assert entry_id is not None


async def test_rejects_an_unknown_source_type_value(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  async with refused(session, match=r"(?i)source_type_check"):
    await session.execute(
      text("""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
        VALUES (:id, :u, :c, :fp, 0, 'A', '2026-06-01', 'bogus', 'not_a_real_source', 'draft')
      """),
      {"id": uuid4(), "u": seeded.user_id, "c": seeded.company_id, "fp": seeded.fiscal_period_id},
    )
