"""Port of src/lib/bookkeeping/__tests__/business-event-rpc.test.ts (4 cases; 3 here), through
engine.replace_opening_balance_entry, a door that hands its SqlBusinessEventLink to the posting function. The link of the
doors that commit through the functions of other modules is test_engine_posting_doors.py's.

Not ported (1): "retries without them once" on PGRST202 / 42883 answers a database without the migration, and a Python
function has no deploy skew.
"""

from typing import Any

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.service import BookkeepingDatabaseError
from api.sie import service as sie
from api.tests.bookkeeping.engine_api05 import seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.test_opening_balance_replacement import replacement_input
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINK = {"ids": ["ev-1", None], "mode": "strict"}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def handed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any] | None) -> list[dict[str, Any]]:
  """The event parameters of each call the door made to a posting function that refuses."""
  calls: list[dict[str, Any]] = []

  async def refuse(*_args: Any, **event_params: Any) -> None:
    calls.append(event_params)
    raise journal_rpc.RpcError("BUSINESS_EVENT_LINK_REFUSED", "23514")

  monkeypatch.setattr(sie, "commit_opening_balance_replacement", refuse)
  s = await seeded(session, "1930", "2010")
  old = await insert_posted_journal_entry(
    session, s, voucher_number=1, source_type="opening_balance", lines=(Line("1930", debit_amount=100), Line("2010", credit_amount=100))
  )
  with pytest.raises(BookkeepingDatabaseError, match="BUSINESS_EVENT_LINK_REFUSED"):
    await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, str(old), replacement_input(s), options)
  return calls


async def test_without_a_link_one_call_nothing_added(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  assert await handed(session, monkeypatch, None) == [{}]


async def test_with_a_link_the_ids_and_the_mode_and_a_strict_refusal_is_not_retried_unlinked(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  assert await handed(session, monkeypatch, {"businessEvents": LINK}) == [{"event_ids": ["ev-1", None], "event_mode": "strict"}]
