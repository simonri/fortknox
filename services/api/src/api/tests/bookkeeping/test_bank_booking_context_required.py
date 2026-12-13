"""Port of src/lib/bookkeeping/__tests__/bank-booking-context-required.test.ts (4, bookkeeping.delta.08).

guard_bank_booking_context refuses (23514, BANK_BOOKING_CONTEXT_REQUIRED) to post a verifikat with source_type
'bank_transaction' whose bank_booking_context does not name its source row. The refusal is answered by its own name,
with where to book the row, not as the generic database error.

2026-11-16: such a draft (left without its context) was committed from the verifikat list and the person read
"Verifikationen kunde inte sparas. Försök igen.", twice. A bank_transaction draft that does name its row (an API
integration's own) still commits through the generic commit.

Fortknox: the TS mocked the commit RPC; here the kept guard trigger refuses on real Postgres, on the bank world of
tests/banking/test_pg_bank_booking_context.py. The named code (errors.ts BookkeepingDatabaseError) comes with
bookkeeping.delta.20, which brings src/lib/bookkeeping/errors.ts to f55bc8614: those two cases wait on it.
"""

import json

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.tests.banking.test_pg_bank_booking_context import World, set_up
from api.tests.bookkeeping.engine_api05 import record_events
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SENTENCE = (
  "Utkastet kommer från en banktransaktion men saknar kopplingen till den, så det kan inte bokföras härifrån. "
  + "Öppna transaktionen under Transaktioner och bokför den där. Är den redan bokförd behövs inte utkastet."
)


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  return await set_up(session)


class TestBankBookingContextRequired:
  @pytest.mark.needs_stub("src/lib/bookkeeping/errors.ts BANK_BOOKING_CONTEXT_REQUIRED mapping (bookkeeping.delta.20)")
  async def test_commit_entry_the_guard_refusing_the_draft_surfaces_as_the_named_code_nothing_posted(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = record_events(monkeypatch)
    await w.set_context([])

    with pytest.raises(BookkeepingDatabaseError) as failure:
      await engine.commit_entry(w.session, w.owner.company_id, w.owner.user_id, str(w.entry_id))

    assert (failure.value.code, failure.value.pgCode) == ("BANK_BOOKING_CONTEXT_REQUIRED", "23514")
    assert emitted.events == []
    assert await w.entry() == ("draft", 0)

  async def test_commit_entry_a_bank_transaction_draft_that_names_its_row_is_committed_as_before(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = record_events(monkeypatch)

    entry = await engine.commit_entry(w.session, w.owner.company_id, w.owner.user_id, str(w.entry_id))

    assert (entry["id"], entry["status"]) == (str(w.entry_id), "posted")
    assert entry["voucher_number"] > 0
    assert [kind for kind, _ in emitted.events] == ["journal_entry.committed"]

  @pytest.mark.needs_stub("src/lib/bookkeeping/errors.ts BANK_BOOKING_CONTEXT_REQUIRED mapping (bookkeeping.delta.20)")
  async def test_answers_409_with_where_to_book_the_row_the_same_sentence_wherever_it_is_shown(self) -> None:
    error = BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_CONTEXT_REQUIRED", "23514")
    response = error_response(error)
    body = json.loads(bytes(response.body))
    assert response.status_code == 409
    assert body["error"]["code"] == "BANK_BOOKING_CONTEXT_REQUIRED"
    assert body["error"]["message"] == SENTENCE
    assert get_error_message(error) == SENTENCE

  async def test_leaves_every_other_check_violation_the_generic_database_error(self) -> None:
    assert BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_CONTEXT_INVALID", "23514").code == "BOOKKEEPING_DATABASE_ERROR"
    assert BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_CONTEXT_REQUIRED", "23505").code == "BOOKKEEPING_DATABASE_ERROR"
