"""Port of tests/pg/inline-rattelse-stornoed-original.pg.test.ts (migration 20261124183000).

A verifikat in a locked year is corrected with a storno in the first open period, and the original stays 'posted' in
its own year. Once that year is unlocked, an inline rättelse could change the original under the storno that already
reverses it. This proves:

1. correct_entry_lines_inline and correct_entry_metadata refuse such an original, for a backend caller and for a
   signed-in member, with the sentence the application answers, and nothing is written.
2. Inline rättelse still works in the same reopened year for a verifikat no storno reverses, and for one whose storno
   is only a draft.

Dropped: "signatures, security and grants" (2 cases: the RPCs are Python functions of api.bookkeeping.journal_rpc).
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError, commit_journal_entry, correct_entry_lines_inline, correct_entry_metadata
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.test_pg_inline_date_rattelse_booked_salary_run import State, World, new_world
from api.tests.fixtures.pg import Line, as_user, insert_draft_journal_entry, insert_lines, scalar
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REFUSAL = "Verifikationen är redan rättad med storno i en senare period"
ORIGINAL_DATE = date(2025, 11, 15)
# The struck 6110 debit, replaced by the same amount on 5460.
REPLACEMENT = [{"account_number": "5460", "debit_amount": 1250, "credit_amount": 0}]
UNTOUCHED = (("1930", 0, 1250), ("6110", 1250, 0))
STRUCK = (("1930", 0, 1250), ("5460", 1250, 0))


@dataclass(frozen=True, slots=True)
class Original:
  id: UUID
  expense_line_id: UUID


@dataclass(frozen=True, slots=True)
class Books:
  """2025 holds three posted verifikat: one a posted storno in 2026 reverses (booked while 2025 was locked), one with
  only a draft storno, one with none. 2025 is unlocked again, so only the refusal under test can stop a rättelse."""

  w: World
  stornoed: Original
  draft_stornoed: Original
  plain: Original
  storno_id: UUID

  async def lines(self, original: Original, user_id: UUID | None) -> dict[str, Any]:
    return await correct_entry_lines_inline(self.w.session, self.w.seeded.company_id, original.id, [original.expense_line_id], REPLACEMENT, user_id)

  async def metadata(self, original: Original, description: str | None, entry_date: str | None, user_id: UUID | None) -> dict[str, Any]:
    return await correct_entry_metadata(self.w.session, self.w.seeded.company_id, original.id, description, entry_date, user_id)


async def post_original(w: World, description: str) -> Original:
  """A posted 6110 / 1930 verifikat in 2025."""
  entry_id = await insert_draft_journal_entry(w.session, w.seeded, fiscal_period_id=w.fp2025, entry_date=ORIGINAL_DATE, description=description)
  await insert_lines(w.session, entry_id, (Line("6110", debit_amount=1250), Line("1930", credit_amount=1250)))
  await commit_journal_entry(w.session, w.seeded.company_id, entry_id)
  line = await scalar(w.session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '6110'", e=entry_id)
  return Original(entry_id, line)


async def draft_storno(w: World, original: Original, description: str) -> UUID:
  """A draft storno of the original in the open 2026."""
  storno_id = await insert_draft_journal_entry(w.session, w.seeded, entry_date=date(2026, 3, 2), source_type="storno", description=description)
  await w.execute("UPDATE journal_entries SET reverses_id = :o WHERE id = :s", o=original.id, s=storno_id)
  await insert_lines(w.session, storno_id, (Line("1930", debit_amount=1250), Line("6110", credit_amount=1250)))
  return storno_id


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  w = await new_world(session)
  # The replacement line's account must be in the chart.
  await w.execute(
    """
    INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
    VALUES (:u, :c, '5460', 'Förbrukningsmaterial', 5, 'expense', 'debit') ON CONFLICT DO NOTHING
    """,
    u=w.seeded.user_id,
    c=w.seeded.company_id,
  )
  stornoed = await post_original(w, "Kontorsmaterial")
  draft_stornoed = await post_original(w, "Pennor")
  plain = await post_original(w, "Papper")

  await w.set_locked(w.fp2025)
  storno_id = await draft_storno(w, stornoed, "Storno av verifikat (2025-11-15): Kontorsmaterial")
  await commit_journal_entry(session, w.seeded.company_id, storno_id)
  # Never posted: a draft storno reverses nothing.
  await draft_storno(w, draft_stornoed, "Storno av verifikat (2025-11-15): Pennor")
  await w.set_locked(w.fp2025, False)
  return Books(w, stornoed, draft_stornoed, plain, storno_id)


class TestInlineRattelseOfAVerifikatAPostedStornoAlreadyReverses:
  async def test_refuses_the_lines_and_the_text_and_date_for_a_backend_caller_writing_nothing(self, books: Books) -> None:
    w, user_id = books.w, books.w.seeded.user_id
    # The moved storno stands in 2026; the original stays posted in its reopened year.
    [storno] = await rows(w.session, "SELECT status, reverses_id, fiscal_period_id FROM journal_entries WHERE id = :s", s=books.storno_id)
    assert storno == {"status": "posted", "reverses_id": books.stornoed.id, "fiscal_period_id": w.fp2026}

    with pytest.raises(RpcError, match=REFUSAL):
      await books.lines(books.stornoed, user_id)
    with pytest.raises(RpcError, match=REFUSAL):
      await books.metadata(books.stornoed, "Annan text", "2025-11-20", user_id)
    # A no-op text change is refused too: the verifikat is not a rättelse target at all.
    with pytest.raises(RpcError, match=REFUSAL):
      await books.metadata(books.stornoed, None, None, user_id)

    assert await w.state(books.stornoed.id) == State("posted", "Kontorsmaterial", ORIGINAL_DATE, UNTOUCHED, ())

  async def test_refuses_a_signed_in_member_calling_the_rpcs_directly(self, books: Books) -> None:
    w = books.w
    async with as_user(w.session, w.seeded.user_id, w.seeded.company_id):
      with pytest.raises(RpcError, match=REFUSAL):
        await books.lines(books.stornoed, None)
      with pytest.raises(RpcError, match=REFUSAL):
        await books.metadata(books.stornoed, "Annan text", None, None)
    assert await w.state(books.stornoed.id) == State("posted", "Kontorsmaterial", ORIGINAL_DATE, UNTOUCHED, ())

  async def test_still_corrects_a_verifikat_no_storno_reverses_in_the_same_reopened_year(self, books: Books) -> None:
    w = books.w
    result = await books.lines(books.plain, w.seeded.user_id)
    assert (result["struck_count"], result["added_count"]) == (1, 1)
    assert (await books.metadata(books.plain, "Papper, rättad text", "2025-11-20", w.seeded.user_id))["changed"] is True
    state = await w.state(books.plain.id)
    assert sorted(state.log) == ["lines", "metadata"]
    assert (state.status, state.description, state.entry_date, state.lines) == ("posted", "Papper, rättad text", date(2025, 11, 20), STRUCK)

  async def test_still_corrects_a_verifikat_whose_storno_is_only_a_draft(self, books: Books) -> None:
    assert (await books.lines(books.draft_stornoed, books.w.seeded.user_id))["struck_count"] == 1
    assert await books.w.state(books.draft_stornoed.id) == State("posted", "Pennor", ORIGINAL_DATE, STRUCK, ("lines",))
