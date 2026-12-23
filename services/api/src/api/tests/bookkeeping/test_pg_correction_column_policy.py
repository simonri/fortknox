"""Port of src/lib/core/bookkeeping/__tests__/correction-column-policy.pg.test.ts (2 cases): the class guard for crm#1078.

correct_entry dropped the note of every corrected verifikat because the rättelse header listed the columns to copy and
`notes` was never listed. CORRECTION_COLUMN_POLICY names every journal_entries column and what the rättelse does with
it; this holds that table against the real schema. A migration that adds a column to journal_entries fails here until
someone decides whether a correction carries it.
"""

import pytest
from api.bookkeeping.correction_column_policy import CORRECTION_COLUMN_POLICY
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.tests.fixtures.pg import Line, Seeded, insert_lines, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOTE = "Deltagare: två kunder. Syfte: genomgång av avtalet."


async def committed(session: AsyncSession, s: Seeded, insert: str, *lines: Line, **params: object) -> str:
  entry_id = (await session.execute(text(insert), {"u": s.user_id, "c": s.company_id, "p": s.fiscal_period_id, **params})).scalar_one()
  await insert_lines(session, entry_id, lines)
  await commit_journal_entry(session, s.company_id, entry_id)
  return str(entry_id)


class TestCorrectionColumnPolicyAgainstTheRealJournalEntriesTable:
  async def test_classifies_every_column_of_the_table_and_nothing_that_is_not_a_column(self, session: AsyncSession) -> None:
    columns = set(
      (
        await session.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'journal_entries'"))
      ).scalars()
    )
    assert columns - set(CORRECTION_COLUMN_POLICY) == set(), "decide whether the rättelse carries the column, then add it to CORRECTION_COLUMN_POLICY"
    assert set(CORRECTION_COLUMN_POLICY) - columns == set(), "CORRECTION_COLUMN_POLICY lists a column journal_entries no longer has: remove it"

  async def test_accepts_a_rattelse_that_carries_the_carried_columns_and_leaves_the_original_and_the_storno_alone(self, session: AsyncSession) -> None:
    """The unit tests prove the header carries what the table says. This proves the database takes it: a carried column
    guarded by a trigger would be refused here, not in production."""
    s = await seed_company(session)
    carried = [column for column, policy in CORRECTION_COLUMN_POLICY.items() if policy == "carried"]
    assert "notes" in carried
    carried_list = ", ".join(f'"{column}"' for column in carried)
    head = """INSERT INTO journal_entries
      (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status, """

    original = await committed(
      session,
      s,
      head + "notes) VALUES (gen_random_uuid(), :u, :c, :p, 0, 'A', '2026-06-15', 'Lunch', 'manual', 'draft', :notes) RETURNING id",
      Line("5410", 1000, 0),
      Line("1930", 0, 1000),
      notes=NOTE,
    )
    # Storno: the columns correct_entry writes, nothing carried.
    storno = await committed(
      session,
      s,
      head + "reverses_id) VALUES (gen_random_uuid(), :u, :c, :p, 0, 'A', '2026-06-15', 'Storno: Lunch', 'storno', 'draft', CAST(:o AS uuid)) RETURNING id",
      Line("1930", 1000, 0),
      Line("5410", 0, 1000),
      o=original,
    )
    # Rättelse: the written columns plus the carried ones, copied as they are.
    correction = await committed(
      session,
      s,
      head
      + f"correction_of_id, {carried_list}) SELECT gen_random_uuid(), :u, :c, :p, 0, 'A', '2026-06-15', 'Rättelse: Lunch', 'correction', 'draft', o.id, "
      + ", ".join(f'o."{column}"' for column in carried)
      + " FROM journal_entries o WHERE o.id = CAST(:o AS uuid) RETURNING id",
      Line("5420", 1200, 0),
      Line("1930", 0, 1200),
      o=original,
    )
    await session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = CAST(:s AS uuid) WHERE id = CAST(:o AS uuid) AND status = 'posted'"),
      {"s": storno, "o": original},
    )

    rows = await session.execute(
      text(f"SELECT id::text AS id, status, source_type, {carried_list} FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[]))"),
      {"ids": [original, storno, correction]},
    )
    by_id = {row["id"]: dict(row) for row in rows.mappings()}
    assert [(by_id[i]["status"], by_id[i]["source_type"]) for i in (original, storno, correction)] == [
      ("reversed", "manual"),
      ("posted", "storno"),
      ("posted", "correction"),
    ]
    assert by_id[original]["notes"] == NOTE
    assert {c: by_id[correction][c] for c in carried} == {c: by_id[original][c] for c in carried}
    assert {c: by_id[storno][c] for c in carried} == dict.fromkeys(carried)
