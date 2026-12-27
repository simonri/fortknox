"""Ports of src/extensions/general/skatteverket/__tests__/skattekonto-proposals.test.ts and skattekonto-proposals-failed-read.test.ts. The
TS handed the refresh its matches; here the matcher finds them in the books."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.logger import create_test_logger
from api.skatteverket import skattekonto_proposals
from api.skatteverket.skattekonto_proposals import RefreshedProposals, refresh_skattekonto_proposals
from api.tests.skatteverket.matching import LINKED_ROWS, Matching
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

OPEN_ROWS = "SELECT id, transaktionsdatum, transaktionstext, belopp_skatteverket, suggested_journal_entry_id"


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  sink: list[Any] = []
  monkeypatch.setattr(skattekonto_proposals, "log", create_test_logger("skattekonto-proposals", sink))
  return sink


@pytest.fixture
def matcher_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []
  find = skattekonto_proposals.find_match_suggestions_bulk

  async def spy(*args: Any) -> Any:
    calls.append(args)
    return await find(*args)

  monkeypatch.setattr(skattekonto_proposals, "find_match_suggestions_bulk", spy)
  return calls


async def inbetalning(matching: Matching, name: str, amount: int, *, on: str) -> UUID:
  return UUID(await matching.entry(name, ("1630", amount, 0), ("1930", 0, amount), on=on))


async def proposals(matching: Matching) -> dict[str, tuple[str | None, bool]]:
  """The stored proposal by row name: the verifikat's name, and whether it is dated."""
  stored = await matching.session.execute(text("SELECT * FROM skattekonto_transactions WHERE company_id = :c"), {"c": matching.company_id})
  names = matching.names
  return {
    names[str(row["id"])]: (names[str(row["suggested_journal_entry_id"])] if row["suggested_journal_entry_id"] else None, row["suggested_at"] is not None)
    for row in stored.mappings()
  }


class TestRefresh:
  async def test_writes_new_proposals_clears_stale_ones_and_leaves_the_rest_alone(self, matching: Matching) -> None:
    old = await inbetalning(matching, "E-old", 999, on="2026-02-11")
    same = await inbetalning(matching, "E-same", 40000, on="2026-04-11")
    await inbetalning(matching, "E-new", 30000, on="2026-08-11")
    await matching.row("r-new", 30000, on="2026-08-12")
    await matching.row("r-stale", 20000, on="2026-06-12", suggested_journal_entry_id=old)
    await matching.row("r-same", 40000, on="2026-04-12", suggested_journal_entry_id=same)
    # Only open, non-ignored, booked rows are considered: these two match verifikat of their own.
    for name, amount, columns in (("r-upcoming", 111, {"status": "upcoming"}), ("r-ignored", 222, {"is_ignored": True})):
      await inbetalning(matching, f"E of {name}", amount, on="2026-09-11")
      await matching.row(name, amount, on="2026-09-12", **columns)

    result = await refresh_skattekonto_proposals(matching.session, matching.company_id)

    assert result == RefreshedProposals(considered=3, proposed=1, cleared=1, unchanged=1)
    assert await proposals(matching) == {
      "r-new": ("E-new", True),
      "r-stale": (None, False),
      # Untouched: stored without a date, and still without one.
      "r-same": ("E-same", False),
      "r-upcoming": (None, False),
      "r-ignored": (None, False),
    }

  async def test_a_link_written_since_the_read_wins(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await inbetalning(matching, "E-new", 30000, on="2026-08-11")
    row = await matching.row("r-new", 30000, on="2026-08-12")
    find = skattekonto_proposals.find_match_suggestions_bulk

    async def linked_meanwhile(*args: Any) -> Any:
      found = await find(*args)
      await matching.books.execute("UPDATE skattekonto_transactions SET journal_entry_id = :e WHERE id = :id", e=entry, id=UUID(row.id))
      return found

    monkeypatch.setattr(skattekonto_proposals, "find_match_suggestions_bulk", linked_meanwhile)
    await refresh_skattekonto_proposals(matching.session, matching.company_id)
    assert await proposals(matching) == {"r-new": (None, False)}

  async def test_answers_zeros_when_the_rows_cannot_be_read(self, matching: Matching, records: list[Any], matcher_calls: list[Any]) -> None:
    await inbetalning(matching, "E-new", 30000, on="2026-08-11")
    await matching.row("r-new", 30000, on="2026-08-12")
    async with matching.failing(OPEN_ROWS):
      assert await refresh_skattekonto_proposals(matching.session, matching.company_id) == RefreshedProposals()
    assert matcher_calls == []
    assert [record["msg"] for record in records] == ["proposal refresh: row read failed"]

  async def test_skips_the_matcher_when_there_are_no_open_rows(self, matching: Matching, matcher_calls: list[Any]) -> None:
    assert await refresh_skattekonto_proposals(matching.session, matching.company_id) == RefreshedProposals()
    assert matcher_calls == []


class TestAReadTheMatcherNeedsFails:
  @pytest_asyncio.fixture(autouse=True)
  async def _a_stored_proposal(self, matching: Matching) -> None:
    entry = await inbetalning(matching, "E", 5000, on="2026-08-11")
    await matching.row("r", 5000, on="2026-08-12", suggested_journal_entry_id=entry)

  async def test_keeps_every_stored_proposal_and_says_so(self, matching: Matching, records: list[Any]) -> None:
    async with matching.failing(LINKED_ROWS):
      assert await refresh_skattekonto_proposals(matching.session, matching.company_id, "1630") == RefreshedProposals()
    assert (await proposals(matching))["r"][0] == "E"
    assert [(record["level"], record["msg"]) for record in records] == [("warn", "proposal refresh: candidates unreadable, stored proposals kept")]

  async def test_keeps_a_proposal_its_candidate_confirms_when_every_read_succeeds(self, matching: Matching) -> None:
    assert await refresh_skattekonto_proposals(matching.session, matching.company_id, "1630") == RefreshedProposals(considered=1, unchanged=1)
    assert (await proposals(matching))["r"][0] == "E"
