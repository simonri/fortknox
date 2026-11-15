"""Port of tests/pg/journal-entry-lines-single-side.pg.test.ts (#2551: a journal line carries one side only).

The engine refuses a line with both debit_amount and credit_amount above zero, but a direct SQL statement
bypasses it. The CHECK is the backstop. Such a line cancels itself, check_journal_entry_balance() sums the two
columns and never fires, and the entry posts as a nollverifikat that storno cannot correct.
"""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Line, Refusal, insert_draft_journal_entry, insert_posted_journal_entry, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "journal_entry_lines_single_side"


async def _draft(session: AsyncSession) -> UUID:
  return await insert_draft_journal_entry(session, await seed_company(session))


async def _insert_line(session: AsyncSession, entry_id: UUID, account: str, debit: str | int, credit: str | int) -> UUID:
  line_id = uuid4()
  await session.execute(
    text("INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:id, :je, :a, :d, :c)"),
    {"id": line_id, "je": entry_id, "a": account, "d": Decimal(debit), "c": Decimal(credit)},
  )
  return line_id


async def _sides(session: AsyncSession, line_id: UUID) -> tuple[Decimal, Decimal]:
  row = (await session.execute(text("SELECT debit_amount, credit_amount FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).one()
  return row[0], row[1]


async def _insert_legacy_both_sides_line(session: AsyncSession, entry_id: UUID) -> UUID:
  """A row stored before the constraint existed: drop it for this one statement and re-add it NOT VALID (its own
  definition, read back from the catalog), with its comment, in the same transaction."""
  definition, comment = (
    await session.execute(
      text("""
        SELECT pg_get_constraintdef(oid), obj_description(oid, 'pg_constraint') FROM pg_constraint
        WHERE conname = :n AND conrelid = 'public.journal_entry_lines'::regclass
      """),
      {"n": CONSTRAINT},
    )
  ).one()
  await session.execute(text(f"ALTER TABLE journal_entry_lines DROP CONSTRAINT {CONSTRAINT}"))
  line_id = await _insert_line(session, entry_id, "1930", 100, 100)
  definition = definition if "NOT VALID" in definition else f"{definition} NOT VALID"
  await session.execute(text(f"ALTER TABLE journal_entry_lines ADD CONSTRAINT {CONSTRAINT} {definition}"))
  if comment:
    await session.execute(text("SELECT set_config('pgtest.single_side_comment', :c, true)"), {"c": comment})
    await session.execute(
      text(f"""
        DO $do$ BEGIN
          EXECUTE format('COMMENT ON CONSTRAINT {CONSTRAINT} ON public.journal_entry_lines IS %L', current_setting('pgtest.single_side_comment'));
        END $do$
      """)
    )
  return line_id


def _is_constraint_rejection(refusal: Refusal) -> None:
  """What the application keys on: the SQLSTATE and the constraint name."""
  assert refusal.sqlstate == "23514"
  assert refusal.constraint == CONSTRAINT
  assert refusal.message.splitlines()[0] == f'new row for relation "journal_entry_lines" violates check constraint "{CONSTRAINT}"'


class TestConstraintShape:
  async def test_is_a_check_on_journal_entry_lines_added_not_valid_commented(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT contype::text, convalidated, pg_get_constraintdef(oid), obj_description(oid, 'pg_constraint') FROM pg_constraint
          WHERE conname = :n AND conrelid = 'public.journal_entry_lines'::regclass
        """),
        {"n": CONSTRAINT},
      )
    ).all()
    assert len(rows) == 1
    contype, validated, definition, comment = rows[0]
    assert contype == "c"
    # NOT VALID: Accounted's prod could hold both-sides rows written before this landed.
    assert validated is False
    assert "NOT VALID" in definition
    assert "debit_amount = (0)::numeric" in definition
    assert "credit_amount = (0)::numeric" in definition
    assert "OR" in definition
    assert "#2551" in comment

  async def test_leaves_the_non_negative_companion_constraint_in_place(self, session: AsyncSession) -> None:
    count = await scalar(
      session,
      "SELECT count(*) FROM pg_constraint WHERE conname = 'journal_entry_lines_amounts_non_negative' AND conrelid = 'public.journal_entry_lines'::regclass",
    )
    assert count == 1


class TestInsert:
  async def test_rejects_a_line_carrying_both_sides(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    async with refused(session) as refusal:
      await _insert_line(session, entry_id, "1930", 100, 100)
    _is_constraint_rejection(refusal)

  async def test_rejects_both_sides_even_when_they_differ(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    async with refused(session) as refusal:
      await _insert_line(session, entry_id, "1930", 100, 40)
    _is_constraint_rejection(refusal)

  async def test_rejects_a_both_sides_line_below_one_ore(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    async with refused(session) as refusal:
      await _insert_line(session, entry_id, "3740", "0.004", "0.004")
    _is_constraint_rejection(refusal)

  async def test_accepts_a_debit_only_line(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_line(session, entry_id, "1930", 100, 0)
    assert await _sides(session, line_id) == (100, 0)

  async def test_accepts_a_credit_only_line(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_line(session, entry_id, "3001", 0, 100)
    assert await _sides(session, line_id) == (0, 100)

  async def test_still_accepts_a_zero_line(self, session: AsyncSession) -> None:
    """The engine refuses those, the constraint does not."""
    entry_id = await _draft(session)
    line_id = await _insert_line(session, entry_id, "1930", 0, 0)
    assert await _sides(session, line_id) == (0, 0)


class TestUpdate:
  async def test_rejects_filling_in_the_second_side_on_a_one_sided_line(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_line(session, entry_id, "1930", 100, 0)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE journal_entry_lines SET credit_amount = 100 WHERE id = :id"), {"id": line_id})
    _is_constraint_rejection(refusal)
    assert await _sides(session, line_id) == (100, 0)

  async def test_accepts_flipping_a_line_to_the_other_side_in_one_statement(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_line(session, entry_id, "3740", "0.25", 0)
    await session.execute(text("UPDATE journal_entry_lines SET debit_amount = 0, credit_amount = 0.25 WHERE id = :id"), {"id": line_id})
    assert await _sides(session, line_id) == (0, Decimal("0.25"))


class TestTheNollverifikatTheIssueReported:
  async def test_cannot_be_posted_any_more(self, session: AsyncSession) -> None:
    """The both-sides line is refused before commit."""
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded, description="Nollverifikat, 1930 D 100 / C 100")
    async with refused(session) as refusal:
      await _insert_line(session, entry_id, "1930", 100, 100)
    _is_constraint_rejection(refusal)
    assert await scalar(session, "SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = :id", id=entry_id) == 0

  async def test_the_same_amounts_split_across_two_one_sided_lines_still_post(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(
      session, seeded, voucher_number=1, lines=(Line("1930", debit_amount=100), Line("3001", credit_amount=100))
    )
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"

  async def test_a_posted_insert_carrying_a_both_sides_line_is_refused_outright(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await insert_posted_journal_entry(session, seeded, voucher_number=2, lines=(Line("1930", debit_amount=100, credit_amount=100),))
    _is_constraint_rejection(refusal)


class TestLegacyBothSidesRows:
  async def test_seeds_one_by_dropping_and_re_adding_the_constraint_not_valid(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_legacy_both_sides_line(session, entry_id)
    assert await _sides(session, line_id) == (100, 100)
    validated = (
      await session.execute(
        text("SELECT convalidated FROM pg_constraint WHERE conname = :n AND conrelid = 'public.journal_entry_lines'::regclass"), {"n": CONSTRAINT}
      )
    ).scalars()
    assert list(validated) == [False]

  async def test_survives_until_its_next_update_which_is_then_refused(self, session: AsyncSession) -> None:
    """The NOT VALID trade-off."""
    entry_id = await _draft(session)
    line_id = await _insert_legacy_both_sides_line(session, entry_id)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE journal_entry_lines SET line_description = 'Rättad' WHERE id = :id"), {"id": line_id})
    _is_constraint_rejection(refusal)
    assert await _sides(session, line_id) == (100, 100)

  async def test_is_repaired_by_netting_the_two_amounts_onto_one_side(self, session: AsyncSession) -> None:
    entry_id = await _draft(session)
    line_id = await _insert_legacy_both_sides_line(session, entry_id)
    # debit 100 / credit 100 nets to zero: the repair Accounted's data fix applied.
    await session.execute(text("UPDATE journal_entry_lines SET debit_amount = 0, credit_amount = 0 WHERE id = :id"), {"id": line_id})
    assert await _sides(session, line_id) == (0, 0)
