"""Ports of src/lib/rate-limits/__tests__/{agent,inbox}.test.ts.

The TS mocked `supabase.rpc`. The agent quota RPC is the agent module's (a stub), so its wrapper is driven through a
stand-in for that function, as the TS did. The inbox quota RPC is platform's and is ported here, so the inbox cases
run against the real counters in Postgres (the windows pre-filled to the cap where a case needs a limit hit).
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.common.db.context import DBContext, current_db_context
from api.rate_limit import inbox
from api.rate_limit.agent import AgentLimitResult, agent_rate_limit_response_body, check_agent_rate_limit
from api.rate_limit.inbox import check_inbox_upload_rate_limit
from api.tests.fixtures.pg import as_user, insert_company, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def rpc(monkeypatch: pytest.MonkeyPatch, *, data: Any = None, error: Exception | None = None) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def check_and_increment_agent_quota(session: Any, user_id: Any, minute_max: int, day_max: int) -> Any:
    calls.append((user_id, minute_max, day_max))
    if error is not None:
      raise error
    return data

  monkeypatch.setattr(agent_service, "check_and_increment_agent_quota", check_and_increment_agent_quota)
  return calls


class TestCheckAgentRateLimit:
  @pytest.mark.asyncio
  async def test_returns_ok_true_when_the_rpc_says_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc(monkeypatch, data={"ok": True})
    result = await check_agent_rate_limit(None, "user-1")  # type: ignore[arg-type]
    assert result.ok is True
    assert result.scope is None

  @pytest.mark.asyncio
  async def test_returns_ok_false_with_minute_scope_and_retry_when_the_minute_window_is_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc(monkeypatch, data={"ok": False, "scope": "minute", "retry_after_sec": 60})
    result = await check_agent_rate_limit(None, "user-1")  # type: ignore[arg-type]
    assert result == AgentLimitResult(ok=False, scope="minute", retry_after_sec=60)

  @pytest.mark.asyncio
  async def test_returns_ok_false_with_day_scope_when_the_day_window_is_hit(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc(monkeypatch, data={"ok": False, "scope": "day", "retry_after_sec": 3600})
    result = await check_agent_rate_limit(None, "user-1")  # type: ignore[arg-type]
    assert result.scope == "day"
    assert result.retry_after_sec == 3600

  @pytest.mark.asyncio
  async def test_fails_open_when_the_rpc_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc(monkeypatch, error=RuntimeError("boom"))
    result = await check_agent_rate_limit(None, "user-1")  # type: ignore[arg-type]
    assert result.ok is True

  @pytest.mark.asyncio
  async def test_passes_generous_caps_keyed_per_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = rpc(monkeypatch, data={"ok": True})
    await check_agent_rate_limit(None, "user-xyz")  # type: ignore[arg-type]
    assert calls == [("user-xyz", 30, 1000)]


class TestAgentRateLimitResponseBody:
  def test_day_scope_gives_the_daily_limit_message(self) -> None:
    assert "dagens gräns" in agent_rate_limit_response_body(AgentLimitResult(ok=False, scope="day"))["error"].lower()

  def test_minute_scope_gives_the_try_again_soon_message(self) -> None:
    assert "förfrågningar" in agent_rate_limit_response_body(AgentLimitResult(ok=False, scope="minute"))["error"].lower()


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


async def fill_window(session: AsyncSession, company_id: UUID, kind: str, count: int) -> None:
  # now() is the transaction's start, so these keys are the ones the quota check computes in the same transaction.
  key = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI')" if kind == "minute" else "to_char(now() AT TIME ZONE 'Europe/Stockholm', 'YYYY-MM-DD')"
  await session.execute(
    text(f"INSERT INTO inbox_rate_counters (company_id, window_kind, window_key, count) VALUES (:c, :k, {key}, :n)"),
    {"c": company_id, "k": kind, "n": count},
  )


def own_sessions(session: AsyncSession) -> Any:
  """The quota's own sessions (it commits independently of the caller, as the RPC did), on the test connection so
  they see the test's uncommitted rows: each commit releases a savepoint."""
  return async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")


def caller_ctx(session: AsyncSession) -> DBContext:
  """The request session's context (as_user's user), which the quota's own session must be handed."""
  return current_db_context(session) or DBContext()


async def counts(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  rows = await session.execute(text("SELECT window_kind, count FROM inbox_rate_counters WHERE company_id = :c"), {"c": company_id})
  return {row[0]: row[1] for row in rows}


class TestCheckInboxUploadRateLimit:
  @pytest.mark.asyncio
  async def test_returns_ok_true_when_the_quota_says_ok(self, session: AsyncSession, company: tuple[UUID, UUID]) -> None:
    _, company_id = company
    result = await check_inbox_upload_rate_limit(own_sessions(session), company_id, ctx=DBContext())
    assert result.ok is True
    assert result.scope is None
    assert await counts(session, company_id) == {"minute": 1, "day": 1}

  @pytest.mark.asyncio
  async def test_returns_ok_false_with_minute_scope_and_retry_after_when_the_minute_window_is_hit(
    self, session: AsyncSession, company: tuple[UUID, UUID]
  ) -> None:
    _, company_id = company
    await fill_window(session, company_id, "minute", 30)
    result = await check_inbox_upload_rate_limit(own_sessions(session), company_id, ctx=DBContext())
    assert (result.ok, result.scope, result.retry_after_sec) == (False, "minute", 60)
    # The refused attempt is not counted.
    assert await counts(session, company_id) == {"minute": 30}

  @pytest.mark.asyncio
  async def test_returns_ok_false_with_day_scope_when_the_day_window_is_hit(self, session: AsyncSession, company: tuple[UUID, UUID]) -> None:
    _, company_id = company
    await fill_window(session, company_id, "day", 500)
    result = await check_inbox_upload_rate_limit(own_sessions(session), company_id, ctx=DBContext())
    assert (result.ok, result.scope, result.retry_after_sec) == (False, "day", 3600)
    assert await counts(session, company_id) == {"minute": 0, "day": 500}

  @pytest.mark.asyncio
  async def test_fails_open_when_the_quota_check_errors(self, session: AsyncSession, company: tuple[UUID, UUID]) -> None:
    # A signed-in caller who is not a member is refused by the quota function (42501); the wrapper fails open.
    _, company_id = company
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      result = await check_inbox_upload_rate_limit(own_sessions(session), company_id, ctx=caller_ctx(session))
    assert result.ok is True
    assert await counts(session, company_id) == {}
    with pytest.raises(inbox.QuotaUnauthorizedError):
      async with as_user(session, stranger):
        await inbox.check_and_increment_inbox_quota(own_sessions(session), company_id, 30, 500, ctx=caller_ctx(session))

  @pytest.mark.asyncio
  async def test_passes_the_configured_minute_and_day_caps_to_the_quota(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def check_and_increment_inbox_quota(sessionmaker: Any, company_id: Any, minute_max: int, day_max: int, *, ctx: Any) -> dict[str, Any]:
      calls.append((company_id, minute_max, day_max))
      return {"ok": True}

    monkeypatch.setattr(inbox, "check_and_increment_inbox_quota", check_and_increment_inbox_quota)
    await check_inbox_upload_rate_limit(None, "company-xyz", ctx=DBContext())  # type: ignore[arg-type]
    assert calls == [("company-xyz", 30, 500)]

  @pytest.mark.asyncio
  async def test_a_member_is_counted(self, session: AsyncSession, company: tuple[UUID, UUID]) -> None:
    user_id, company_id = company
    await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": company_id, "u": user_id})
    async with as_user(session, user_id, company_id):
      assert (await check_inbox_upload_rate_limit(own_sessions(session), company_id, ctx=caller_ctx(session))).ok is True
    assert await counts(session, company_id) == {"minute": 1, "day": 1}

  @pytest.mark.asyncio
  async def test_regression_the_quota_commits_in_its_own_transaction(self, session: AsyncSession, company: tuple[UUID, UUID]) -> None:
    # Fortknox regression: the RPC was its own request and committed on its own, so an upload whose own work rolls
    # back has still used its quota. The counters move in a session of the quota's own, which it commits (a refused
    # attempt's un-bump too); a 42501 refusal commits nothing.
    _, company_id = company
    commits: list[bool] = []
    maker = own_sessions(session)

    class Recording:
      def __call__(self) -> Any:
        own = maker()
        real_commit = own.commit

        async def commit() -> None:
          commits.append(True)
          await real_commit()

        own.commit = commit  # type: ignore[method-assign]
        return own

    assert (await check_inbox_upload_rate_limit(Recording(), company_id, ctx=DBContext())).ok is True  # type: ignore[arg-type]
    assert commits == [True]
    await session.execute(text("UPDATE inbox_rate_counters SET count = 30 WHERE company_id = :c AND window_kind = 'minute'"), {"c": company_id})
    assert (await check_inbox_upload_rate_limit(Recording(), company_id, ctx=DBContext())).scope == "minute"  # type: ignore[arg-type]
    assert commits == [True, True]
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert (await check_inbox_upload_rate_limit(Recording(), company_id, ctx=caller_ctx(session))).ok is True  # type: ignore[arg-type]
    assert commits == [True, True]
