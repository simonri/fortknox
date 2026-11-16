"""Port of tests/pg/dimensions-generated-cutover.pg.test.ts (20260702230000, dimensions PR9): journal_entry_lines'
cost_center/project are GENERATED ALWAYS AS (NULLIF(dimensions->>'1'/'6','')) STORED, so writing only the bag gives the
mirrors; an INSERT that names a mirror column is refused; a bag-only update of a draft line recomputes them.
"""

import pytest
from api.tests.fixtures.pg import insert_draft_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_derives_cost_center_and_project_from_the_bag_on_insert_and_an_empty_bag_yields_nulls(session: AsyncSession) -> None:
  entry_id = await insert_draft_journal_entry(session, await seed_company(session))

  rows = (
    (
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
          VALUES (:e, '4010', 1000, 0, '{"1":"KS01","6":"P001"}'::jsonb),
                 (:e, '1930', 0, 1000, '{}'::jsonb)
          RETURNING dimensions, cost_center, project
        """),
        {"e": entry_id},
      )
    )
    .mappings()
    .all()
  )

  tagged = next(r for r in rows if r["dimensions"].get("1"))
  assert tagged["cost_center"] == "KS01"
  assert tagged["project"] == "P001"

  untagged = next(r for r in rows if not r["dimensions"].get("1"))
  assert untagged["cost_center"] is None
  assert untagged["project"] is None


async def test_rejects_an_insert_that_names_a_mirror_column_explicitly(session: AsyncSession) -> None:
  entry_id = await insert_draft_journal_entry(session, await seed_company(session))

  async with refused(session, "(?i)non-DEFAULT value into column"):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions, cost_center)
        VALUES (:e, '4010', 1000, 0, '{"1":"KS01"}'::jsonb, 'KS01')
      """),
      {"e": entry_id},
    )


async def test_mirrors_recompute_when_a_draft_bag_is_updated(session: AsyncSession) -> None:
  entry_id = await insert_draft_journal_entry(session, await seed_company(session))
  line_id = (
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
        VALUES (:e, '4010', 500, 0, '{"6":"P001"}'::jsonb) RETURNING id
      """),
      {"e": entry_id},
    )
  ).scalar_one()

  await session.execute(text("""UPDATE journal_entry_lines SET dimensions = '{"1":"KS02"}'::jsonb WHERE id = :id"""), {"id": line_id})
  after = (await session.execute(text("SELECT cost_center, project FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).one()
  assert after.cost_center == "KS02"
  assert after.project is None
