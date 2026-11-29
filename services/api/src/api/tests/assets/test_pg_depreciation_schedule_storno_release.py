"""Port of tests/pg/depreciation-schedule-storno-release.pg.test.ts (migration 20260925194235): a
depreciation_schedules row may be released from its voucher (journal_entry_id -> NULL, posted_at -> NULL) ONLY when
that voucher is status 'reversed' AND a posted source_type='storno' entry with reverses_id pointing at it exists: the
chain only the engine's reverse_entry produces. The kept enforce_depreciation_schedule_immutability trigger decides.

Pinned: (a) after a storno the release succeeds, is audited, and commit_asset_depreciation (api.assets.service) can
post the period again; (b) without a posted storno the release is still refused; (c) every other change to a linked
row is still refused, storno or not. Runs in the test's session (api.tests.fixtures.pg conventions).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.tests.assets.pg_assets import commit_depreciation, insert_asset, insert_depreciation_draft, schedule
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_fiscal_period, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RELEASE_SQL = "UPDATE depreciation_schedules SET journal_entry_id = NULL, posted_at = NULL WHERE id = :id"


class Posted:
  def __init__(self, seed: Seeded, asset_id: UUID, entry_id: UUID, schedule_id: UUID) -> None:
    self.seed = seed
    self.asset_id = asset_id
    self.entry_id = entry_id
    self.schedule_id = schedule_id


async def seed_posted(session: AsyncSession, amount: int = 20000) -> Posted:
  seed = await seed_company(session)
  asset_id = await insert_asset(session, seed, name="Dator")
  entry_id = await insert_depreciation_draft(session, seed, amount=amount, name="Dator")
  row = await commit_depreciation(session, seed, asset_id, entry_id, amount)
  await commit_checks(session)
  return Posted(seed, asset_id, entry_id, row["schedule_id"])


async def storno(
  session: AsyncSession, seed: Seeded, original_id: UUID, voucher_number: int, *, storno_status: str = "posted", mark_reversed: bool = True
) -> UUID:
  """Mirror what reverse_entry writes: a balanced storno with reverses_id, posted (or left at `storno_status`), then
  the original flipped to 'reversed'. The TS's own transaction for the storno is a savepoint here, with the deferred
  balance checks run where its COMMIT ran them."""
  storno_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                     description, source_type, status, reverses_id)
        VALUES (:id, :u, :c, :fp, :n, 'A', '2026-12-31', 'Makulering: avskrivning', 'storno', 'draft', :orig)
      """),
      {"id": storno_id, "u": seed.user_id, "c": seed.company_id, "fp": seed.fiscal_period_id, "n": voucher_number, "orig": original_id},
    )
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        SELECT :id, account_number, credit_amount, debit_amount FROM journal_entry_lines WHERE journal_entry_id = :orig
      """),
      {"id": storno_id, "orig": original_id},
    )
    if storno_status == "posted":
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": storno_id})
    await commit_checks(session)
  if mark_reversed:
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"id": original_id, "s": storno_id})
  return storno_id


async def audit_rows(session: AsyncSession, schedule_id: UUID, action: str | None = None) -> list[dict[str, object]]:
  return [
    dict(r)
    for r in (
      await session.execute(
        text("""
          SELECT old_state, new_state FROM audit_log
           WHERE table_name = 'depreciation_schedules' AND record_id = :id AND (CAST(:action AS text) IS NULL OR action = :action)
        """),
        {"id": schedule_id, "action": action},
      )
    )
    .mappings()
    .all()
  ]


class TestStornoReleaseA:
  async def test_releases_the_link_after_a_posted_storno_audits_it_and_lets_the_period_be_re_posted(self, session: AsyncSession) -> None:
    posted = await seed_posted(session, 20000)
    await storno(session, posted.seed, posted.entry_id, 900)

    await session.execute(text(RELEASE_SQL), {"id": posted.schedule_id})

    released = await schedule(session, posted.schedule_id)
    assert released["journal_entry_id"] is None
    assert released["posted_at"] is None
    assert released["planned_depreciation"] == 20000

    audit = await audit_rows(session, posted.schedule_id, "UPDATE")
    assert len(audit) == 1
    assert audit[0]["old_state"]["journal_entry_id"] == str(posted.entry_id)  # type: ignore[index]
    assert audit[0]["new_state"]["journal_entry_id"] is None  # type: ignore[index]

    # The corrected avskrivning (e.g. a longer useful life) books through the register again and the same row is
    # adopted, not duplicated.
    redraft = await insert_depreciation_draft(session, posted.seed, amount=12000, name="Dator")
    row = await commit_depreciation(session, posted.seed, posted.asset_id, redraft, 12000)
    assert row["schedule_id"] == posted.schedule_id
    reposted = await schedule(session, posted.schedule_id)
    assert reposted["journal_entry_id"] == redraft
    assert reposted["posted_at"] is not None
    assert reposted["planned_depreciation"] == 12000

    # Only the release is audited, not the re-link.
    assert len(await audit_rows(session, posted.schedule_id)) == 1

  async def test_an_authenticated_company_member_can_release_it_the_reverse_entry_path_runs_as_the_user(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900)

    async with as_user(session, posted.seed.user_id, posted.seed.company_id):
      rows = (await session.execute(text(RELEASE_SQL + " RETURNING journal_entry_id"), {"id": posted.schedule_id})).mappings().all()
    assert [dict(r) for r in rows] == [{"journal_entry_id": None}]


class TestNoReleaseWithoutAPostedStornoB:
  async def test_refuses_to_release_a_live_posted_voucher(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    async with refused(session) as r:
      await session.execute(text(RELEASE_SQL), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"
    assert (await schedule(session, posted.schedule_id))["journal_entry_id"] == posted.entry_id

  async def test_refuses_when_the_voucher_is_flagged_reversed_but_no_storno_exists(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": posted.entry_id})
    async with refused(session) as r:
      await session.execute(text(RELEASE_SQL), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"

  async def test_refuses_when_the_storno_is_not_posted(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900, storno_status="draft")
    async with refused(session) as r:
      await session.execute(text(RELEASE_SQL), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"

  async def test_refuses_when_a_posted_storno_exists_but_the_voucher_is_not_marked_reversed(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900, mark_reversed=False)
    async with refused(session) as r:
      await session.execute(text(RELEASE_SQL), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"


class TestOtherImmutableColumnsStillRefusedC:
  async def test_refuses_changing_planned_depreciation_together_with_the_release(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900)
    async with refused(session) as r:
      await session.execute(
        text("UPDATE depreciation_schedules SET journal_entry_id = NULL, posted_at = NULL, planned_depreciation = 1 WHERE id = :id"),
        {"id": posted.schedule_id},
      )
    assert r.sqlstate == "23514"

  async def test_refuses_a_release_that_keeps_posted_at(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900)
    async with refused(session) as r:
      await session.execute(text("UPDATE depreciation_schedules SET journal_entry_id = NULL WHERE id = :id"), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"

  async def test_refuses_re_pointing_a_reversed_link_straight_at_another_voucher(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900)
    other = await insert_depreciation_draft(session, posted.seed, amount=20000, name="Dator")
    async with refused(session) as r:
      await session.execute(text("UPDATE depreciation_schedules SET journal_entry_id = :e WHERE id = :id"), {"id": posted.schedule_id, "e": other})
    assert r.sqlstate == "23514"

  async def test_refuses_changing_planned_depreciation_or_the_period_on_a_linked_row_even_after_storno(self, session: AsyncSession) -> None:
    posted = await seed_posted(session)
    await storno(session, posted.seed, posted.entry_id, 900)
    async with refused(session) as r:
      await session.execute(text("UPDATE depreciation_schedules SET planned_depreciation = 1 WHERE id = :id"), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"

    period_2027 = await insert_fiscal_period(
      session, posted.seed.user_id, posted.seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
    )
    async with refused(session) as r:
      await session.execute(text("UPDATE depreciation_schedules SET fiscal_period_id = :fp WHERE id = :id"), {"id": posted.schedule_id, "fp": period_2027})
    assert r.sqlstate == "23514"

    row = await schedule(session, posted.schedule_id)
    assert row["journal_entry_id"] == posted.entry_id
    assert row["planned_depreciation"] == 20000
