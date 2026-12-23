"""Port of tests/pg/journal-entry-followups.pg.test.ts (migration 20261028210100): journal_entry_followups, one row per
posted or reversed journal entry with what happened to it after it was booked.

(a) Tenancy. Fortknox has no RLS (PLAN 4.1): a read of the view carries the company in its filter, as every
    repository read does, so these cases read one company's rows and find none of another's in any column. The view
    keeps security_invoker. Dropped: "shows a signed-in user without membership nothing" (a user of no company
    resolves none, so there is no read to make; the 403 is RequestContext's).
(b) The derivations: the decision that produced an entry, a storno reversal (reversed_at, days_to_reversal), inline
    rättelser (count, first), the VAT declaration of the period (monthly, quarterly, calendar and broken
    räkenskapsår; incomplete and dismissed deadlines do not count), and period lock and company lock date.

Fixtures go through the posting paths: entries are posted by commit_journal_entry, reversed by the engine's
reverse_entry and corrected inline by correct_entry_metadata.
"""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import commit_journal_entry, correct_entry_metadata
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.test_pg_inline_rattelse import insert_chart_account
from api.tests.fixtures.pg import (
  Seeded,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_user,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

USER = CommitActor("user")


async def post_entry(session: AsyncSession, s: Seeded, entry_date: date, fiscal_period_id: UUID | None = None) -> UUID:
  """A balanced draft, posted by commit_journal_entry as the engine's commit_entry does."""
  entry_id = await insert_draft_journal_entry(session, s, entry_date=entry_date, fiscal_period_id=fiscal_period_id, description="Följduppgifter test")
  await insert_balanced_lines(session, entry_id)
  await run_with_actor(USER, lambda: commit_journal_entry(session, s.company_id, entry_id, "user_accept"))
  return entry_id


async def correct_description(session: AsyncSession, s: Seeded, entry_id: UUID, description: str) -> None:
  assert (await correct_entry_metadata(session, s.company_id, entry_id, description, None, s.user_id))["changed"] is True


async def insert_vat_deadline(
  session: AsyncSession, s: Seeded, type_: str, tax_period: str, completed_at: datetime | None, status: str, *, dismissed: bool = False
) -> None:
  await session.execute(
    text("""
      INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period,
                             is_completed, completed_at, status, dismissed_at)
      VALUES (:c, :u, 'Momsdeklaration ' || CAST(:period AS text), '2027-02-12', 'tax', :type, :period, :done, :at, :status,
              CASE WHEN CAST(:dismissed AS boolean) THEN now() END)
    """),
    {
      "c": s.company_id,
      "u": s.user_id,
      "period": tax_period,
      "type": type_,
      "done": completed_at is not None,
      "at": completed_at,
      "status": status,
      "dismissed": dismissed,
    },
  )


async def insert_operation_decision(session: AsyncSession, s: Seeded, entry_id: UUID, operation_id: UUID, outcome: str, created_at: datetime) -> UUID:
  changed = outcome == "changed"
  proposal = {"source": "pending_operation", "source_id": str(operation_id), "rank": 0, "proposal": {"operation_type": "create_voucher"}}
  return await scalar(
    session,
    """
    INSERT INTO suggestion_log (company_id, kind, pending_operation_id, suggestions, acted_on, final, outcome, actor_type, resolved_by, created_at)
    VALUES (:c, 'operation', :op, CAST(:suggestions AS jsonb), :acted_on, CAST(:final AS jsonb), :outcome, 'user', :u, :at) RETURNING id
    """,
    c=s.company_id,
    op=operation_id,
    suggestions=json.dumps([proposal] if changed else []),
    acted_on=0 if changed else None,
    final=json.dumps({"journal_entry_id": str(entry_id), "operation_type": "create_voucher"}),
    outcome=outcome,
    u=s.user_id,
    at=created_at,
  )


class World:
  """Company A: open 2026, locked 2025. Company B: one entry, its own decision and rättelse. Company C: a broken
  räkenskapsår 2025-07-01 to 2026-06-30."""

  a: Seeded
  b: Seeded
  c: Seeded
  a2025: UUID
  decision: UUID
  operation: UUID

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.e: dict[str, UUID] = {}

  async def build(self) -> None:
    session = self.session
    a = self.a = await seed_company(session)
    self.a2025 = await insert_fiscal_period(session, a.user_id, a.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    b = self.b = await seed_company(session)
    c_user = await insert_user(session)
    c_company = await insert_company(session, c_user)
    await insert_company_member(session, c_company, c_user)
    broken = await insert_fiscal_period(session, c_user, c_company, name="2025/2026", period_start=date(2025, 7, 1), period_end=date(2026, 6, 30))
    c = self.c = Seeded(c_user, c_company, broken)

    e = self.e
    e["decided"] = await post_entry(session, a, date(2026, 6, 15))
    e["reversed"] = await post_entry(session, a, date(2026, 3, 10))
    e["corrected"] = await post_entry(session, a, date(2026, 8, 5))
    e["dismissed_vat"] = await post_entry(session, a, date(2026, 9, 3))
    e["covered"] = await post_entry(session, a, date(2025, 2, 10), self.a2025)
    e["locked_only"] = await post_entry(session, a, date(2025, 5, 15), self.a2025)
    # reverse_entry resolves the storno's accounts in the chart.
    for account in ("1930", "3001"):
      await insert_chart_account(session, a.company_id, a.user_id, account)
    storno = await run_with_actor(USER, lambda: engine.reverse_entry(session, a.company_id, a.user_id, str(e["reversed"])))
    e["storno"] = UUID(storno["id"])
    e["b"] = await post_entry(session, b, date(2026, 6, 15))
    e["c"] = await post_entry(session, c, date(2026, 2, 10))
    # A draft is not a booked entry.
    e["draft"] = await insert_draft_journal_entry(session, a, entry_date=date(2026, 6, 20), description="Utkast")

    # Two inline rättelser on one entry; one in company B.
    await correct_description(session, a, e["corrected"], "Rättad text")
    await correct_description(session, a, e["corrected"], "Rättad text igen")
    await correct_description(session, b, e["b"], "Rättad i B")

    # Two decisions booked e["decided"] (the newer one wins); company B logs a decision naming A's entry, which must
    # not count for A.
    self.operation = uuid4()
    await insert_operation_decision(session, a, e["decided"], uuid4(), "manual", datetime(2026, 6, 15, 8, tzinfo=UTC))
    self.decision = await insert_operation_decision(session, a, e["decided"], self.operation, "changed", datetime(2026, 6, 15, 9, tzinfo=UTC))
    await insert_operation_decision(session, b, e["decided"], uuid4(), "manual", datetime(2026, 6, 15, 10, tzinfo=UTC))

    # VAT filing records: the period's completed moms deadline.
    await insert_vat_deadline(session, a, "moms_monthly", "2026-06", datetime(2026, 7, 12, 10, tzinfo=UTC), "confirmed")
    await insert_vat_deadline(session, a, "moms_quarterly", "2026-Q1", datetime(2026, 5, 12, 12, tzinfo=UTC), "submitted")
    await insert_vat_deadline(session, a, "moms_monthly", "2026-08", None, "upcoming")
    await insert_vat_deadline(session, a, "moms_monthly", "2026-09", datetime(2026, 10, 12, 12, tzinfo=UTC), "submitted", dismissed=True)
    await insert_vat_deadline(session, a, "moms_yearly", "2025", datetime(2026, 2, 20, 12, tzinfo=UTC), "submitted")
    await insert_vat_deadline(session, c, "moms_yearly", "2025/2026", datetime(2026, 9, 1, 12, tzinfo=UTC), "confirmed")
    # B's filing of the same month is B's alone.
    await insert_vat_deadline(session, b, "moms_monthly", "2026-03", datetime(2026, 4, 12, 12, tzinfo=UTC), "confirmed")

    # Close the books on 2025: the period is locked, and the company lock date covers only the first quarter.
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": self.a2025})
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2025-03-31')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": a.company_id},
    )

  async def rows_of(self, s: Seeded) -> list[dict[str, Any]]:
    return await rows(self.session, "SELECT * FROM journal_entry_followups WHERE company_id = :c", c=s.company_id)

  async def row(self, entry: str, s: Seeded | None = None) -> dict[str, Any]:
    [found] = [row for row in await self.rows_of(s or self.a) if row["journal_entry_id"] == self.e[entry]]
    return found


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  fake_engine_owner_stubs(monkeypatch)
  w = World(session)
  await w.build()
  return w


def vat(row: dict[str, Any]) -> tuple[Any, ...]:
  return row["vat_period_declared"], row["vat_declared_at"], row["vat_declaration_source"]


class TestTenancy:
  async def test_is_created_with_security_invoker(self, session: AsyncSession) -> None:
    assert "security_invoker=true" in await scalar(session, "SELECT reloptions FROM pg_class WHERE oid = 'public.journal_entry_followups'::regclass")

  async def test_shows_a_companys_booked_entries_and_none_of_another_companys(self, world: World) -> None:
    booked = ("decided", "reversed", "corrected", "dismissed_vat", "covered", "locked_only", "storno")
    found = await world.rows_of(world.a)
    assert sorted(row["journal_entry_id"] for row in found) == sorted(world.e[name] for name in booked)

  async def test_reads_the_other_companys_row_with_that_companys_own_facts(self, world: World) -> None:
    [row] = await world.rows_of(world.b)
    assert row["journal_entry_id"] == world.e["b"]
    # Company B's rättelse is B's; its decision names no entry of B's.
    assert (row["inline_correction_count"], row["suggestion_count"]) == (1, 0)


class TestDerivations:
  async def test_carries_the_identity_and_commit_stamp_of_the_entry(self, world: World) -> None:
    row = await world.row("decided")
    assert (row["company_id"], row["voucher_series"], row["entry_date"]) == (world.a.company_id, "A", date(2026, 6, 15))
    assert (row["status"], row["source_type"], row["fiscal_period_id"]) == ("posted", "manual", world.a.fiscal_period_id)
    assert (row["committed_by"], row["committed_actor_type"]) == (world.a.user_id, "user")
    assert row["voucher_number"] > 0
    assert isinstance(row["committed_at"], datetime)

  async def test_names_the_newest_decision_that_booked_the_entry_its_outcome_and_operation(self, world: World) -> None:
    def decision(row: dict[str, Any]) -> tuple[Any, ...]:
      return tuple(row[key] for key in ("suggestion_log_id", "suggestion_kind", "suggestion_outcome", "suggestion_count", "pending_operation_id"))

    assert decision(await world.row("decided")) == (world.decision, "operation", "changed", 2, world.operation)
    assert decision(await world.row("corrected")) == (None, None, None, 0, None)

  async def test_sets_reversed_at_and_days_to_reversal_on_a_reversed_entry(self, world: World) -> None:
    def reversal(row: dict[str, Any]) -> tuple[Any, ...]:
      return tuple(row[key] for key in ("status", "storno_journal_entry_id", "reversed_at", "days_to_reversal"))

    storno_committed_at = await scalar(world.session, "SELECT committed_at FROM journal_entries WHERE id = :e", e=world.e["storno"])
    assert storno_committed_at is not None
    assert reversal(await world.row("reversed")) == ("reversed", world.e["storno"], storno_committed_at, 0)
    assert reversal(await world.row("decided")) == ("posted", None, None, None)
    # The storno is a booked entry of its own, never reversed itself.
    storno = await world.row("storno")
    assert (storno["source_type"], *reversal(storno)) == ("storno", "posted", None, None, None)

  async def test_counts_inline_rattelser_and_keeps_the_first_one(self, world: World) -> None:
    first = await scalar(world.session, "SELECT min(created_at) FROM journal_entry_rattelse_log WHERE journal_entry_id = :e", e=world.e["corrected"])
    assert first is not None
    corrected, untouched = await world.row("corrected"), await world.row("decided")
    assert (corrected["inline_correction_count"], corrected["first_inline_correction_at"]) == (2, first)
    assert (untouched["inline_correction_count"], untouched["first_inline_correction_at"]) == (0, None)

  async def test_reads_the_vat_declaration_of_the_period_containing_the_entry(self, world: World) -> None:
    # June 2026, filed monthly and confirmed by Skatteverket.
    assert vat(await world.row("decided")) == (True, datetime(2026, 7, 12, 10, tzinfo=UTC), "skatteverket")
    # March 2026, in a quarter marked filed by hand; B's March filing is B's.
    assert vat(await world.row("reversed")) == (True, datetime(2026, 5, 12, 12, tzinfo=UTC), "manual")
    # August: the deadline is not completed. September: completed but dismissed.
    assert vat(await world.row("corrected")) == (False, None, None)
    assert vat(await world.row("dismissed_vat")) == (False, None, None)
    # 2025, a calendar räkenskapsår declared yearly.
    assert vat(await world.row("locked_only")) == (True, datetime(2026, 2, 20, 12, tzinfo=UTC), "manual")
    # A broken räkenskapsår is filed under tax_period YYYY-1/YYYY.
    assert vat(await world.row("c", world.c)) == (True, datetime(2026, 9, 1, 12, tzinfo=UTC), "skatteverket")

  async def test_shows_the_period_lock_and_whether_the_company_lock_date_covers_the_entry(self, world: World) -> None:
    covered = await world.row("covered")
    assert (covered["fiscal_period_id"], covered["fiscal_period_closed"], covered["fiscal_period_closed_at"]) == (world.a2025, False, None)
    assert (covered["company_lock_date"], covered["covered_by_lock_date"]) == (date(2025, 3, 31), True)
    assert isinstance(covered["fiscal_period_locked_at"], datetime)

    locked_only = await world.row("locked_only")
    assert isinstance(locked_only["fiscal_period_locked_at"], datetime)
    assert locked_only["covered_by_lock_date"] is False

    open_ = await world.row("decided")
    assert (open_["fiscal_period_locked_at"], open_["fiscal_period_closed"], open_["covered_by_lock_date"]) == (None, False, False)

  async def test_shows_when_a_closed_period_was_closed(self, world: World) -> None:
    await world.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = '2026-03-01T09:00:00Z' WHERE id = :p"), {"p": world.a2025})
    row = await world.row("covered")
    assert (row["fiscal_period_closed"], row["fiscal_period_closed_at"]) == (True, datetime(2026, 3, 1, 9, tzinfo=UTC))
