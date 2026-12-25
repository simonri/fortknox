"""What the posting port's tests share: an adapter that only records, and refusals of the business_events write made by
the database itself (the TS mocked the client's insert)."""

from typing import Any
from unittest.mock import AsyncMock

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class FakeAdapter:
  """PostingAdapter: every method answers and keeps its calls."""

  id = "ledger"

  def __init__(self) -> None:
    entry = {"id": "je-1"}
    self.create_journal_entry = AsyncMock(return_value=entry)
    self.create_journal_entries = AsyncMock(side_effect=lambda *_, inputs, **__: [{"id": f"je-set-{i + 1}"} for i, _ in enumerate(inputs)])
    self.create_draft_entry = AsyncMock(return_value=entry)
    self.commit_entry = AsyncMock(return_value=entry)
    self.reverse_entry = AsyncMock(return_value=entry)
    self.correct_entry = AsyncMock(return_value={"reversal": {"id": "je-storno"}, "corrected": {"id": "je-correction"}})
    self.commit_sql_posting = AsyncMock(return_value={"ok": True})

  @property
  def called(self) -> list[str]:
    return [name for name, mock in vars(self).items() if mock.await_count]


async def refuse_event_writes(session: AsyncSession, *, sqlstate: str = "42501", when: str = "true") -> None:
  """Every insert into business_events (or those `when` picks by NEW) fails with `sqlstate`."""
  await session.execute(
    text(f"""
      CREATE OR REPLACE FUNCTION pg_temp.refuse_business_event() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN IF {when} THEN RAISE EXCEPTION 'business_events refused' USING ERRCODE = '{sqlstate}'; END IF; RETURN NEW; END; $$
    """)
  )
  await session.execute(
    text("CREATE OR REPLACE TRIGGER refuse_business_event BEFORE INSERT ON business_events FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_business_event()")
  )


async def accept_event_writes(session: AsyncSession) -> None:
  await session.execute(text("DROP TRIGGER refuse_business_event ON business_events"))


async def events_of(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """In insertion order: cmin is the inserting command's number; ctid is not, Postgres reuses rolled-back rows' space."""
  rows = await session.execute(
    text("SELECT to_jsonb(e) AS event FROM business_events e WHERE company_id = :c ORDER BY created_at, cmin::text::bigint"), {"c": company_id}
  )
  return [row.event for row in rows]
