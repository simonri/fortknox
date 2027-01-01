"""The assistant's stored thread (agent.api.01): ports of src/lib/agent/ask/__tests__/persist.test.ts and
src/lib/agent/pending/__tests__/reject-conversation-pending.test.ts, over real rows, and of the quota RPC the agent routes
count with."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.agent import service
from api.agent.ask.persist import (
  CHAT_INTENT_ID,
  HISTORY_MAX_CHARS,
  HISTORY_MAX_MESSAGES,
  ResolvedConversation,
  load_chat_history,
  persist_assistant_turn,
  persist_user_turn,
  resolve_chat_conversation,
)
from api.agent.pending.reject_conversation import reject_pending_for_conversation
from api.common.db import DBContext, set_session_context
from api.common.zod import js_length
from api.tests.agent.conftest import colleague, conversation, insert_row, pending_operation, second_company
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def stored(session: AsyncSession, conversation_id: str) -> Any:
  found = await session.execute(text("SELECT * FROM agent_conversations WHERE id = CAST(:id AS uuid)"), {"id": conversation_id})
  return found.one()


class TestResolveChatConversation:
  async def test_creates_a_general_help_conversation_titled_from_the_first_question(self, session: AsyncSession, tenant: Seeded) -> None:
    question = "  Hur bokför jag en lunch med en kund?  "
    made = await resolve_chat_conversation(session, tenant.user_id, tenant.company_id, None, question, "report:vat:2026-07")
    assert made is not None and made.created is True
    row = await stored(session, made.conversation_id)
    assert (row.company_id, row.user_id, row.intent_id) == (tenant.company_id, tenant.user_id, CHAT_INTENT_ID)
    assert (row.context_ref, row.title) == ("report:vat:2026-07", "Hur bokför jag en lunch med en kund?")

  async def test_falls_back_to_a_default_title_when_the_first_question_is_blank(self, session: AsyncSession, tenant: Seeded) -> None:
    made = await resolve_chat_conversation(session, tenant.user_id, tenant.company_id, None, "   ")
    assert made is not None
    row = await stored(session, made.conversation_id)
    assert (row.title, row.context_ref) == ("Fråga din assistent", None)

  async def test_resumes_an_owned_general_help_thread(self, session: AsyncSession, tenant: Seeded) -> None:
    own = await conversation(session, tenant, intent_id=CHAT_INTENT_ID)
    assert await resolve_chat_conversation(session, tenant.user_id, tenant.company_id, own, "q") == ResolvedConversation(own, created=False)

  async def test_refuses_a_colleagues_another_companys_and_a_tool_loop_thread(self, session: AsyncSession, tenant: Seeded) -> None:
    refused = [
      await conversation(session, tenant, user_id=await colleague(session, tenant)),
      await conversation(session, tenant, company_id=await second_company(session, tenant)),
      await conversation(session, tenant, intent_id="transaction.categorization"),
      str(uuid4()),
    ]
    for thread in refused:
      assert await resolve_chat_conversation(session, tenant.user_id, tenant.company_id, thread, "q") is None


class TestPersistTurns:
  async def messages(self, session: AsyncSession, thread: str) -> list[tuple[str, Any]]:
    found = await session.execute(
      text("SELECT role, content FROM agent_messages WHERE conversation_id = CAST(:id AS uuid) ORDER BY created_at"), {"id": thread}
    )
    return [(row.role, row.content) for row in found]

  async def test_appends_the_question_and_the_answer_and_rolls_the_conversation_forward(self, session: AsyncSession, tenant: Seeded) -> None:
    thread = await conversation(session, tenant)
    await persist_user_turn(session, thread, "Stämmer momsen?")
    assert (await stored(session, thread)).last_message_at is None
    await persist_assistant_turn(session, thread, "Ja, momsen stämmer.")
    assert await self.messages(session, thread) == [
      ("user", [{"type": "text", "text": "Stämmer momsen?"}]),
      ("assistant", [{"type": "text", "text": "Ja, momsen stämmer."}]),
    ]
    row = await stored(session, thread)
    assert row.last_message_preview == "Ja, momsen stämmer." and row.last_message_at is not None

  async def test_raises_if_the_insert_fails(self, session: AsyncSession, tenant: Seeded) -> None:
    """The append-only audit must not silently drop turns."""
    with pytest.raises(SQLAlchemyError):
      async with session.begin_nested():
        await persist_user_turn(session, str(uuid4()), "q")

  async def test_truncates_a_long_preview_to_200_chars_with_an_ellipsis(self, session: AsyncSession, tenant: Seeded) -> None:
    thread = await conversation(session, tenant)
    await persist_assistant_turn(session, thread, "x" * 500)
    assert (await stored(session, thread)).last_message_preview == "x" * 199 + "…"


class TestLoadChatHistory:
  @pytest_asyncio.fixture
  async def thread(self, session: AsyncSession, tenant: Seeded) -> str:
    return await conversation(session, tenant)

  async def write(self, session: AsyncSession, thread: str, *rows: tuple[str, Any] | tuple[str, Any, bool]) -> None:
    """Messages oldest first, a minute apart; a string is one text block, a third item `hidden`."""
    for i, (role, content, *hidden) in enumerate(rows):
      blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
      at = datetime(2026, 7, 1, tzinfo=UTC) + timedelta(minutes=i)
      await insert_row(session, "agent_messages", conversation_id=thread, role=role, content=blocks, created_at=at, hidden=bool(hidden and hidden[0]))

  async def history(self, session: AsyncSession, thread: str) -> list[tuple[str, str]]:
    return [(turn.role, turn.text) for turn in await load_chat_history(session, thread)]

  async def test_returns_the_thread_oldest_first(self, session: AsyncSession, thread: str) -> None:
    turns = [("user", "Vad är min största utgift?"), ("assistant", "12 345 kr på 5010.")]
    await self.write(session, thread, *turns)
    assert await self.history(session, thread) == turns

  async def test_drops_hidden_scaffolding_tool_rows_and_tool_only_turns(self, session: AsyncSession, thread: str) -> None:
    await self.write(
      session,
      thread,
      ("user", "[prompt template]", True),
      ("user", "Kolla momsen."),
      ("assistant", [{"type": "tool_use", "id": "tu_1", "name": "x", "input": {}}]),
      ("tool", [{"type": "tool_result", "tool_use_id": "tu_1", "content": "{}"}]),
      ("assistant", "Klart."),
    )
    assert await self.history(session, thread) == [("user", "Kolla momsen."), ("assistant", "Klart.")]

  async def test_merges_consecutive_turns_of_one_role(self, session: AsyncSession, thread: str) -> None:
    """A question whose answer failed, then its retry."""
    await self.write(session, thread, ("user", "Hur gick juli?"), ("user", "Igen?"), ("assistant", "Svar."))
    assert await self.history(session, thread) == [("user", "Hur gick juli?\n\nIgen?"), ("assistant", "Svar.")]

  async def test_never_opens_with_an_assistant_turn_whose_question_fell_off_the_window(self, session: AsyncSession, thread: str) -> None:
    await self.write(session, thread, ("assistant", "A"), ("user", "b?"), ("assistant", "B"))
    assert await self.history(session, thread) == [("user", "b?"), ("assistant", "B")]

  async def test_reads_only_the_newest_messages(self, session: AsyncSession, thread: str) -> None:
    await self.write(session, thread, *[("user" if i % 2 == 0 else "assistant", str(i)) for i in range(HISTORY_MAX_MESSAGES + 4)])
    assert [turn for _, turn in await self.history(session, thread)] == [str(i) for i in range(4, HISTORY_MAX_MESSAGES + 4)]

  async def test_trims_the_oldest_until_the_text_fits(self, session: AsyncSession, thread: str) -> None:
    await self.write(session, thread, *[("user" if i % 2 == 0 else "assistant", f"{5 - i}{'x' * 2_500}") for i in range(6)])
    turns = await self.history(session, thread)
    assert sum(js_length(turn) for _, turn in turns) <= HISTORY_MAX_CHARS
    assert turns[0][0] == "user"
    assert turns[-1][1].startswith("0")

  async def test_clamps_a_single_oversized_turn(self, session: AsyncSession, thread: str) -> None:
    await self.write(session, thread, ("user", "y" * 9_000), ("assistant", "Svar."))
    turns = await self.history(session, thread)
    assert len(turns) == 2
    assert len(turns[0][1]) < 3_100 and turns[0][1].endswith("…")

  async def test_raises_on_a_read_error(self, session: AsyncSession, tenant: Seeded) -> None:
    """Never a silent answer without context."""
    async with session.begin_nested() as savepoint:
      await session.execute(text("ALTER TABLE agent_messages RENAME TO agent_messages_gone"))
      with pytest.raises(SQLAlchemyError):
        await load_chat_history(session, str(uuid4()))
      await savepoint.rollback()

  async def test_is_empty_for_a_thread_with_nothing_readable(self, session: AsyncSession, thread: str) -> None:
    assert await self.history(session, thread) == []


class TestRejectPendingForConversation:
  async def test_rejects_only_the_pending_rows_of_the_conversation(self, session: AsyncSession, tenant: Seeded) -> None:
    await set_session_context(session, DBContext(user_id=tenant.user_id, company_id=tenant.company_id, actor_type="user"))
    thread = str(uuid4())
    mine = [await pending_operation(session, tenant, thread) for _ in range(2)]
    await pending_operation(session, tenant, thread, status="rejected", rejection_reason="Annat")
    await pending_operation(session, tenant, str(uuid4()))
    assert await reject_pending_for_conversation(session, tenant.company_id, thread) == 2
    rows = await session.execute(text("SELECT id FROM pending_operations WHERE rejection_reason = 'Ej godkänd i assistenten' AND resolved_at IS NOT NULL"))
    assert sorted(str(row.id) for row in rows) == sorted(mine)

  async def test_returns_0_when_nothing_was_pending(self, session: AsyncSession, tenant: Seeded) -> None:
    await set_session_context(session, DBContext(user_id=tenant.user_id, company_id=tenant.company_id, actor_type="user"))
    assert await reject_pending_for_conversation(session, tenant.company_id, str(uuid4())) == 0


class TestAgentQuota:
  async def test_counts_each_person_by_minute_and_day(self, session: AsyncSession, tenant: Seeded) -> None:
    async def call(minute_max: int = 2, day_max: int = 3) -> tuple[bool, str | None]:
      data = await service.check_and_increment_agent_quota(session, tenant.user_id, minute_max, day_max)
      return data["ok"], data.get("scope")

    assert [await call() for _ in range(3)] == [(True, None), (True, None), (False, "minute")]
    assert [await call(minute_max=100) for _ in range(2)] == [(True, None), (False, "day")]
    other = await service.check_and_increment_agent_quota(session, await colleague(session, tenant), 2, 3)
    assert other["ok"] is True
