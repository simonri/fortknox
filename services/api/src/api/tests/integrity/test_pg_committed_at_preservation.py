"""Port of tests/pg/committed-at-preservation.pg.test.ts: set_committed_at on draft -> posted (20260806160000) and the audit
row of a preserved preset (20260810121000).

A preset committed_at survives only for a trusted writer; the timeliness checks (BFL 5 kap) read it as the genuine
transition time, so a signed-in user must never control it: not by a direct UPDATE, nor by posting through
commit_journal_entry. Accounted told the two apart by the JWT claims role. Fortknox has no roles (PLAN 4.1 step 4): a
signed-in caller is a session with a user (app.user_id), a trusted one a session without. Accounted's postgres is a session
with no context at all, and its service_role a backend session with an actor but no user, whose audit row says `none` for
the role as every trusted writer's does.

'does not expose the writer to client roles' refused EXECUTE to a member: there are no grants here, so its counterpart is
that log_committed_at_override is called by the set_committed_at trigger alone and nothing in the application calls it.
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import api
import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry, next_voucher_number
from api.common.db import DBContext, set_session_context
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_balanced_lines, insert_draft_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BACKDATED = datetime(2026, 3, 15, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
POST = "UPDATE journal_entries SET status = 'posted' WHERE id = :id"


async def seed_draft(session: AsyncSession, committed_at: datetime | None = BACKDATED) -> tuple[Seeded, UUID]:
  seeded = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, seeded, entry_date=date(2026, 3, 15), committed_at=committed_at)
  await insert_balanced_lines(session, entry_id)
  return seeded, entry_id


async def post_as_trusted(session: AsyncSession, entry_id: UUID) -> None:
  assert (await session.execute(text(POST), {"id": entry_id})).rowcount == 1
  await commit_checks(session)


async def post_as_member(session: AsyncSession, seeded: Seeded, entry_id: UUID) -> None:
  """A direct draft -> posted from a user session must carry a sequence-issued voucher number (20260902093000)."""
  async with as_user(session, seeded.user_id, seeded.company_id):
    number = await next_voucher_number(session, seeded.company_id, seeded.fiscal_period_id, "A")
    updated = await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = :n WHERE id = :id"), {"id": entry_id, "n": number})
    assert updated.rowcount == 1
    await commit_checks(session)


async def committed_at_of(session: AsyncSession, entry_id: UUID) -> datetime | None:
  return await scalar(session, "SELECT committed_at FROM journal_entries WHERE id = :id", id=entry_id)


async def override_rows(session: AsyncSession, entry_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT new_state FROM audit_log
       WHERE table_name = 'journal_entries' AND record_id = :id AND action = 'COMMITTED_AT_OVERRIDE'
    """),
    {"id": entry_id},
  )
  return list(rows.scalars())


def assert_stamped_now(committed_at: datetime | None, before: datetime) -> None:
  assert committed_at is not None
  assert committed_at != BACKDATED
  assert before - MINUTE <= committed_at <= datetime.now(UTC) + MINUTE


class TestSetCommittedAtTrustedWriterPreservation:
  async def test_preserves_a_backdated_committed_at_when_posting_without_any_context(self, session: AsyncSession) -> None:
    _, entry_id = await seed_draft(session)
    await post_as_trusted(session, entry_id)
    assert await committed_at_of(session, entry_id) == BACKDATED

  async def test_preserves_a_backdated_committed_at_when_posting_as_a_backend_actor(self, session: AsyncSession) -> None:
    seeded, entry_id = await seed_draft(session)
    await set_session_context(session, DBContext(company_id=seeded.company_id, actor_type="system"))
    await post_as_trusted(session, entry_id)
    assert await committed_at_of(session, entry_id) == BACKDATED

  async def test_overwrites_a_preset_committed_at_when_a_signed_in_member_posts(self, session: AsyncSession) -> None:
    seeded, entry_id = await seed_draft(session)
    before = datetime.now(UTC)
    await post_as_member(session, seeded, entry_id)
    assert_stamped_now(await committed_at_of(session, entry_id), before)

  async def test_overwrites_a_preset_committed_at_when_a_signed_in_member_posts_via_commit_journal_entry(self, session: AsyncSession) -> None:
    """The laundering path: the RPC does the UPDATE, and the guard must still see who called it."""
    seeded, entry_id = await seed_draft(session)
    before = datetime.now(UTC)
    async with as_user(session, seeded.user_id, seeded.company_id):
      committed = await commit_journal_entry(session, seeded.company_id, entry_id)
      assert committed["voucher_number"] > 0
      assert_stamped_now(await committed_at_of(session, entry_id), before)

  async def test_stamps_now_when_the_draft_carries_no_committed_at(self, session: AsyncSession) -> None:
    _, entry_id = await seed_draft(session, committed_at=None)
    before = datetime.now(UTC)
    await post_as_trusted(session, entry_id)
    # Stamped at posting time, not the (older) entry_date.
    assert_stamped_now(await committed_at_of(session, entry_id), before)


class TestCommittedAtOverrideAuditTrail:
  """Preserving a preset is a sanctioned override of the behandlingshistorik timestamp, so BFNAR 2013:2 kap 8 wants a
  durable trace: who kept which preset value, and what the wall clock said."""

  async def test_writes_an_override_row_when_a_session_without_context_preserves_a_preset(self, session: AsyncSession) -> None:
    _, entry_id = await seed_draft(session)
    before = datetime.now(UTC)
    await post_as_trusted(session, entry_id)

    rows = await override_rows(session, entry_id)
    assert len(rows) == 1
    assert datetime.fromisoformat(rows[0]["preset_committed_at"]) == BACKDATED
    assert rows[0]["jwt_role"] == "none"
    # The row separates real from preset time: wall_clock is the transition moment, not the backdated stamp.
    assert before - MINUTE <= datetime.fromisoformat(rows[0]["wall_clock"]) <= datetime.now(UTC) + MINUTE

  async def test_writes_the_override_row_for_a_backend_actor(self, session: AsyncSession) -> None:
    seeded, entry_id = await seed_draft(session)
    await set_session_context(session, DBContext(company_id=seeded.company_id, actor_type="system"))
    await post_as_trusted(session, entry_id)

    rows = await override_rows(session, entry_id)
    assert len(rows) == 1
    assert rows[0]["jwt_role"] == "none"
    assert datetime.fromisoformat(rows[0]["preset_committed_at"]) == BACKDATED

  async def test_stamps_wall_clock_at_the_update_moment_not_the_transaction_start(self, session: AsyncSession) -> None:
    """The seeding flows post many entries inside one transaction; now() would pin every override to the BEGIN."""
    _, entry_id = await seed_draft(session)
    transaction_start = await scalar(session, "SELECT now()")
    await session.execute(text("SELECT pg_sleep(1.2)"))
    await post_as_trusted(session, entry_id)
    rows = await override_rows(session, entry_id)
    assert len(rows) == 1
    assert datetime.fromisoformat(rows[0]["wall_clock"]) >= transaction_start + timedelta(seconds=1)

  async def test_writes_no_override_row_when_a_signed_in_member_posts(self, session: AsyncSession) -> None:
    seeded, entry_id = await seed_draft(session)
    await post_as_member(session, seeded, entry_id)
    assert await override_rows(session, entry_id) == []

  async def test_writes_no_override_row_when_the_draft_carries_no_committed_at(self, session: AsyncSession) -> None:
    _, entry_id = await seed_draft(session, committed_at=None)
    await post_as_trusted(session, entry_id)
    assert await override_rows(session, entry_id) == []

  async def test_leaves_the_writer_to_the_trigger_alone(self, session: AsyncSession) -> None:
    callers = await session.execute(
      text("SELECT proname FROM pg_proc WHERE prosrc LIKE '%log_committed_at_override%' AND pronamespace = 'public'::regnamespace")
    )
    assert list(callers.scalars()) == ["set_committed_at"]
    source = Path(api.__file__).parent
    in_the_application = [
      path for path in source.rglob("*.py") if "tests" not in path.relative_to(source).parts and "log_committed_at_override(" in path.read_text()
    ]
    assert in_the_application == []
