"""Port of src/lib/bookkeeping/__tests__/unattended-ceiling.test.ts (13 cases): every commit door that draws a voucher
number asks the actor of the scope first, so nothing above an API key's ceiling reaches the commit. A refusal before
commit_journal_entry draws no number and leaves no gap (BFL 5 kap. 7 §), and a commit without a ceiling reads nothing
extra. Drafts and commits are real rows here; the TS asserted the calls on a mocked client.
"""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from api.assets import service as assets
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_entry_batch import create_journal_entries
from api.bookkeeping.service import UnattendedCommitLimitExceededError
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling, assert_lines_within_unattended_ceiling, debit_total, unattended_ceiling_refusal
from api.bookkeeping.year_end_service import execute_year_end_closing
from api.common.errors import classify_error
from api.tests.bookkeeping.engine_api05 import count_statements, entry_row, record_events, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KEY = CommitActor(type="api_key", label="Bokföringsrobot", unattended_commit_limit=Decimal(10000))


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  record_events(monkeypatch)


def lines(amount: Any) -> list[dict[str, Any]]:
  return [
    {"account_number": "5410", "debit_amount": amount, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": amount},
  ]


async def ledger(session: AsyncSession) -> Seeded:
  return await seeded(session, "1930", "5410")


async def draft(session: AsyncSession, s: Seeded, *debits: int, source_type: str = "manual") -> str:
  entry_id = await insert_draft_journal_entry(session, s, source_type=source_type)
  await insert_lines(session, entry_id, (*(Line("5410", debit_amount=d) for d in debits), Line("1930", credit_amount=sum(debits))))
  return str(entry_id)


async def entry_count(session: AsyncSession, s: Seeded) -> int:
  return await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id}) or 0


def committing(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The entries that reached commit_journal_entry, which still runs."""
  real, seen = journal_rpc.commit_journal_entry, []

  async def spy(session: Any, company_id: Any, entry_id: Any, *args: Any, **kwargs: Any) -> Any:
    seen.append(str(entry_id))
    return await real(session, company_id, entry_id, *args, **kwargs)

  monkeypatch.setattr(journal_rpc, "commit_journal_entry", spy)
  return seen


async def refused(fn: Callable[[], Awaitable[Any]]) -> UnattendedCommitLimitExceededError:
  with pytest.raises(UnattendedCommitLimitExceededError) as raised:
    await run_with_actor(KEY, fn)
  return raised.value


class TestTheCeilingBindingAnActor:
  def test_binds_only_a_key_credential_with_a_positive_limit(self) -> None:
    assert actor_unattended_ceiling(KEY) == 10000
    assert actor_unattended_ceiling(CommitActor(type="mcp_oauth", unattended_commit_limit=Decimal(500))) == 500
    assert actor_unattended_ceiling(CommitActor(type="service_account", unattended_commit_limit=Decimal(500))) == 500
    assert actor_unattended_ceiling(CommitActor(type="api_key")) is None
    assert actor_unattended_ceiling(CommitActor(type="api_key", unattended_commit_limit=Decimal(0))) is None
    # A person, cron or the assistant is never bound, whatever it carries.
    for actor_type in ("user", "cron", "system", "agent_chat"):
      assert actor_unattended_ceiling(CommitActor(type=actor_type, unattended_commit_limit=Decimal(1))) is None  # type: ignore[arg-type]
    assert actor_unattended_ceiling() is None

  def test_refuses_above_the_ceiling_and_lets_the_ceiling_itself_through(self) -> None:
    refusal = unattended_ceiling_refusal(Decimal("10000.01"), KEY)
    assert refusal is not None
    assert (refusal.attempted, refusal.limit) == (Decimal("10000.01"), 10000)
    assert unattended_ceiling_refusal(10000, KEY) is None
    assert unattended_ceiling_refusal(9_000_000, CommitActor(type="user")) is None

  def test_prices_a_verifikat_on_its_debit_side(self) -> None:
    assert debit_total(lines(Decimal("349.5"))) == Decimal("349.5")
    with pytest.raises(UnattendedCommitLimitExceededError):
      assert_lines_within_unattended_ceiling(lines(12000), KEY)
    assert_lines_within_unattended_ceiling(lines(9000), KEY)

  def test_answers_403_with_the_two_numbers_wherever_it_is_thrown(self) -> None:
    classified = classify_error(UnattendedCommitLimitExceededError(12000, 10000))
    assert classified.code == "UNATTENDED_COMMIT_LIMIT_EXCEEDED"
    assert classified.details == {"attempted": 12000, "limit": 10000}


@pytest.mark.asyncio
class TestCommitEntry:
  async def test_refuses_a_12_000_kr_draft_on_a_key_capped_at_10_000_without_calling_the_commit(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await ledger(session)
    entry_id = await draft(session, s, 7000, 5000)
    commits = committing(monkeypatch)
    refusal = await refused(lambda: engine.commit_entry(session, s.company_id, s.user_id, entry_id))
    assert (refusal.code, refusal.attempted, refusal.limit) == ("UNATTENDED_COMMIT_LIMIT_EXCEEDED", 12000, 10000)
    assert commits == []
    row = await entry_row(session, entry_id)
    assert (row["status"], row["voucher_number"]) == ("draft", 0)

  async def test_commits_a_draft_within_the_ceiling(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await ledger(session)
    entry_id = await draft(session, s, 7000, 3000)
    commits = committing(monkeypatch)
    await run_with_actor(KEY, lambda: engine.commit_entry(session, s.company_id, s.user_id, entry_id))
    assert commits == [entry_id]
    assert (await entry_row(session, entry_id))["status"] == "posted"

  @pytest.mark.parametrize("actor", [CommitActor(type="user"), CommitActor(type="api_key", label="x")], ids=["a person", "a key without a ceiling"])
  async def test_does_not_read_the_lines_without_a_ceiling(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, actor: CommitActor) -> None:
    s = await ledger(session)
    entry_id = await draft(session, s, 9_000_000)
    commits = committing(monkeypatch)
    seen = count_statements(monkeypatch, session)
    await run_with_actor(actor, lambda: engine.commit_entry(session, s.company_id, s.user_id, entry_id))
    assert commits == [entry_id]
    assert not [sql for sql in seen.sql if sql.startswith("SELECT debit_amount FROM journal_entry_lines")]


@pytest.mark.asyncio
class TestCreateJournalEntryAndCreateJournalEntries:
  @staticmethod
  def _input(s: Seeded, amount: int) -> dict[str, Any]:
    return {
      "fiscal_period_id": str(s.fiscal_period_id),
      "entry_date": "2026-10-28",
      "description": "Kontorsmaterial",
      "source_type": "manual",
      "lines": lines(amount),
    }

  async def test_refuses_before_a_draft_is_written(self, session: AsyncSession) -> None:
    s = await ledger(session)
    await refused(lambda: engine.create_journal_entry(session, s.company_id, s.user_id, self._input(s, 12000)))
    assert await entry_count(session, s) == 0

  async def test_refuses_a_voucher_set_when_any_voucher_is_above_before_the_first_is_drafted(self, session: AsyncSession) -> None:
    s = await ledger(session)
    await refused(lambda: create_journal_entries(session, s.company_id, s.user_id, [self._input(s, 9000), self._input(s, 12000)]))
    assert await entry_count(session, s) == 0


@pytest.mark.asyncio
class TestCommitStornoOrCorrectionDraft:
  async def test_answers_the_typed_refusal_for_a_storno_above_the_ceiling_without_calling_the_commit(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await ledger(session)
    entry_id = await draft(session, s, 25000)
    commits = committing(monkeypatch)
    result = await run_with_actor(KEY, lambda: engine.commit_storno_or_correction_draft(session, s.company_id, entry_id))
    assert isinstance(result["error"], UnattendedCommitLimitExceededError)
    assert commits == []

  async def test_commits_a_storno_within_the_ceiling(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await ledger(session)
    entry_id = await draft(session, s, 2500)
    commits = committing(monkeypatch)
    result = await run_with_actor(KEY, lambda: engine.commit_storno_or_correction_draft(session, s.company_id, entry_id))
    assert result == {"error": None}
    assert commits == [entry_id]


@pytest.mark.asyncio
class TestCommitAssetDepreciation:
  async def test_cancels_the_draft_and_posts_nothing_above_the_ceiling(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any, **__: Any) -> None:
      raise AssertionError("the depreciation was committed")

    monkeypatch.setattr(assets, "commit_asset_depreciation", never)
    s = await ledger(session)
    entry_id = await draft(session, s, 15000, source_type="year_end")
    link = {"asset_id": "asset-1", "planned_depreciation": 15000, "opening_accumulated_depreciation": 0, "opening_depreciation_date": None}
    row = {"id": entry_id, "fiscal_period_id": str(s.fiscal_period_id)}
    await refused(lambda: engine.commit_asset_depreciation(session, s.company_id, s.user_id, row, link))
    assert (await entry_row(session, entry_id))["status"] == "cancelled"


@pytest.mark.asyncio
class TestExecuteYearEndClosing:
  async def test_is_refused_for_a_key_with_a_ceiling_before_anything_is_read_or_posted(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await ledger(session)
    seen = count_statements(monkeypatch, session)
    refusal = await refused(lambda: execute_year_end_closing(session, s.company_id, s.user_id, str(s.fiscal_period_id)))
    assert (refusal.code, refusal.attempted, refusal.limit) == ("UNATTENDED_COMMIT_LIMIT_EXCEEDED", None, 10000)
    assert seen.sql == []
