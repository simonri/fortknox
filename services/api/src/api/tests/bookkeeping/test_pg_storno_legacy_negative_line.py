"""Port of tests/pg/storno-legacy-negative-line.pg.test.ts: the storno of a verifikat that carries a legacy
negative-side line (debit -0.25, booked before journal_entry_lines_amounts_non_negative, which is NOT VALID).

reverse_entry and correct_entry both take their lines from build_storno_lines (api.bookkeeping.line_side). Pinned here
against the real constraint and the balance trigger:

- the build_storno_lines storno of the legacy verifikat inserts and posts;
- the plain column swap the rättelse used to write is refused (23514 on journal_entry_lines_amounts_non_negative).
"""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.line_side import build_storno_lines
from api.tests.fixtures.pg import Line, Seeded, entry_status, insert_draft_journal_entry, insert_lines, insert_posted_journal_entry, post, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "journal_entry_lines_amounts_non_negative"

LEGACY_LINES = (
  Line("5410", debit_amount=Decimal("1000.25")),
  # The legacy shape: a credit of 0.25 written as a negative debit.
  Line("3740", debit_amount=Decimal("-0.25")),
  Line("2440", credit_amount=1000),
)


async def insert_legacy_verifikat(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  """The stored lines of a posted verifikat with a line written before the constraint existed. The constraint refuses
  that shape on INSERT, so the seed drops it for exactly these statements and re-adds its own definition, read back
  from the catalog; the test's rollback restores the original."""
  definition = (
    await session.execute(
      text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name AND conrelid = 'public.journal_entry_lines'::regclass"),
      {"name": CONSTRAINT},
    )
  ).scalar_one()
  assert "NOT VALID" in definition
  await session.execute(text(f"ALTER TABLE journal_entry_lines DROP CONSTRAINT {CONSTRAINT}"))
  entry_id = await insert_posted_journal_entry(
    session, s, voucher_number=1, entry_date=date(2026, 6, 1), description="Leverantörsfaktura med öresavrundning", lines=LEGACY_LINES
  )
  await session.execute(text(f"ALTER TABLE journal_entry_lines ADD CONSTRAINT {CONSTRAINT} {definition}"))
  rows = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
    {"id": entry_id},
  )
  return [dict(row) for row in rows.mappings()]


class TestStornoOfAVerifikatWithALegacyNegativeSideLine:
  async def test_posts_the_build_storno_lines_storno_the_legacy_line_reverses_to_a_positive_line_on_the_other_side(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_legacy_verifikat(session, s)
    storno = await insert_draft_journal_entry(session, s, source_type="storno", description="Storno", voucher_number=2)

    lines = [Line(line["line"]["account_number"], line["debit_amount"], line["credit_amount"]) for line in build_storno_lines(original)]
    assert [(line.account_number, line.debit_amount, line.credit_amount) for line in lines] == [
      ("5410", 0, Decimal("1000.25")),
      ("3740", Decimal("0.25"), 0),
      ("2440", 1000, 0),
    ]

    await insert_lines(session, storno, lines)
    await post(session, storno)
    assert await entry_status(session, storno) == ("posted", 3)

  async def test_refuses_the_plain_column_swap_the_rattelse_used_to_write(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_legacy_verifikat(session, s)
    storno = await insert_draft_journal_entry(session, s, source_type="storno", description="Storno", voucher_number=2)

    swapped = [Line(line["account_number"], line["credit_amount"], line["debit_amount"]) for line in original]
    async with refused(session) as refusal:
      await insert_lines(session, storno, swapped)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", CONSTRAINT)
