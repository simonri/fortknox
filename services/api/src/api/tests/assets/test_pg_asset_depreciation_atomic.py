"""Port of tests/pg/asset-depreciation-atomic.pg.test.ts (issue #2779, migration 20260920190200): the asset register
and the ledger must not be able to drift apart.

Pinned: the kept BEFORE DELETE guard on depreciation_schedules and its transaction-local gnubok.allow_delete bypass;
commit_asset_depreciation (api.assets.service, ported here) as one transaction; delete_never_posted_asset (likewise)
deciding under the same asset row lock; the two serialising against each other on two real connections; and a
depreciation voucher staying undeletable through delete_last_voucher.

Single-connection cases run in the test's session (api.tests.fixtures.pg conventions); the RPCs are the Python
services, which raise RpcError with the SQL's SQLSTATE. Cases that need two connections that really commit (the
serialisation races and the flag that must not outlive its transaction) run on a scratch database of this module's own
(api.tests.fixtures.scratch), as the TS used two pool clients. Accounted's withUserContext is `as_user`.
"""

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.assets import service as assets
from api.bookkeeping import journal_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.common.db.postgres import create_async_engine
from api.tests.assets.pg_assets import (
  asset_exists,
  commit_depreciation,
  commit_with_opening,
  entry_state,
  insert_asset,
  insert_depreciation_draft,
  insert_unposted_schedule,
  last_voucher_number,
  schedule_rows,
)
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_posted_journal_entry, insert_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


class Posted:
  def __init__(self, seed: Seeded, asset_id: UUID, entry_id: UUID, schedule_id: UUID, voucher_number: int) -> None:
    self.seed = seed
    self.asset_id = asset_id
    self.entry_id = entry_id
    self.schedule_id = schedule_id
    self.voucher_number = voucher_number


async def seed_posted_depreciation(session: AsyncSession) -> Posted:
  """Asset with one planenlig avskrivning posted through the real RPC."""
  seed = await seed_company(session)
  asset_id = await insert_asset(session, seed)
  entry_id = await insert_depreciation_draft(session, seed)
  row = await commit_depreciation(session, seed, asset_id, entry_id)
  await commit_checks(session)
  return Posted(seed, asset_id, entry_id, row["schedule_id"], row["voucher_number"])


async def rpc_refusal(work: Awaitable[Any], match: str | None = None) -> RpcError:
  with pytest.raises(RpcError, match=match) as raised:
    await work
  return raised.value


class TestAPostedRowCannotBeDeleted:
  async def test_refuses_a_direct_delete_of_a_posted_row(self, session: AsyncSession) -> None:
    posted = await seed_posted_depreciation(session)
    async with refused(session) as r:
      await session.execute(text("DELETE FROM depreciation_schedules WHERE id = :id"), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"
    assert len(await schedule_rows(session, posted.asset_id)) == 1

  async def test_refuses_the_cascade_when_the_asset_is_deleted_asset_row_and_voucher_all_survive(self, session: AsyncSession) -> None:
    posted = await seed_posted_depreciation(session)
    async with refused(session) as r:
      await session.execute(text("DELETE FROM assets WHERE id = :id"), {"id": posted.asset_id})
    assert r.sqlstate == "23514"
    assert await asset_exists(session, posted.asset_id)
    rows = await schedule_rows(session, posted.asset_id)
    assert len(rows) == 1
    assert rows[0]["journal_entry_id"] == posted.entry_id
    assert (await entry_state(session, posted.entry_id) or {}).get("status") == "posted"

  async def test_still_lets_an_unposted_draft_row_go_directly_and_through_the_asset_cascade(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    direct = await insert_asset(session, seed)
    direct_row = await insert_unposted_schedule(session, seed, direct)
    await session.execute(text("DELETE FROM depreciation_schedules WHERE id = :id"), {"id": direct_row})
    assert await schedule_rows(session, direct) == []

    cascaded = await insert_asset(session, seed)
    await insert_unposted_schedule(session, seed, cascaded)
    await session.execute(text("DELETE FROM assets WHERE id = :id"), {"id": cascaded})
    assert not await asset_exists(session, cascaded)
    assert await schedule_rows(session, cascaded) == []

  # 'lets a teardown through inside the gnubok.allow_delete window, and the flag does not outlive it' needs a
  # transaction that really ends: TestAllowDeleteWindowOnARealConnection below.


class TestCommitAssetDepreciationIsOneTransaction:
  async def test_posts_the_voucher_and_links_a_new_schedule_row_in_one_call(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)

    row = await commit_depreciation(session, seed, asset_id, entry_id)

    assert row["voucher_number"] == 1
    assert await entry_state(session, entry_id) == {"status": "posted", "voucher_number": 1}
    schedules = await schedule_rows(session, asset_id)
    assert len(schedules) == 1
    assert schedules[0]["id"] == row["schedule_id"]
    assert schedules[0]["journal_entry_id"] == entry_id
    assert schedules[0]["posted_at"] is not None
    assert schedules[0]["planned_depreciation"] == 20000

  async def test_adopts_an_existing_unposted_draft_row_instead_of_inserting_a_second_one(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    draft_row_id = await insert_unposted_schedule(session, seed, asset_id, 19999)
    entry_id = await insert_depreciation_draft(session, seed)

    row = await commit_depreciation(session, seed, asset_id, entry_id)

    assert row["schedule_id"] == draft_row_id
    schedules = await schedule_rows(session, asset_id)
    assert len(schedules) == 1
    assert schedules[0]["journal_entry_id"] == entry_id
    # The posted amount wins over the stale proposal the draft row carried.
    assert schedules[0]["planned_depreciation"] == 20000

  async def test_refuses_a_second_posting_for_the_same_asset_and_period_and_burns_no_voucher_number(self, session: AsyncSession) -> None:
    posted = await seed_posted_depreciation(session)
    second_draft = await insert_depreciation_draft(session, posted.seed)
    before = await last_voucher_number(session, posted.seed)

    error = await rpc_refusal(commit_depreciation(session, posted.seed, posted.asset_id, second_draft))
    assert error.code == "23505"

    assert (await entry_state(session, second_draft) or {}).get("status") == "draft"
    assert await last_voucher_number(session, posted.seed) == before
    schedules = await schedule_rows(session, posted.asset_id)
    assert len(schedules) == 1
    assert schedules[0]["journal_entry_id"] == posted.entry_id

  async def test_a_failure_at_the_link_step_takes_the_voucher_commit_down_with_it(self, session: AsyncSession) -> None:
    # The historical window: voucher committed, then the link write fails. Simulated with a trigger scoped to this one
    # asset (it lives in the test's transaction, and the WHEN clause keeps every other row untouched).
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    before = await last_voucher_number(session, seed)
    fn = f"pg_test_fail_link_{asset_id.hex}"

    await session.execute(
      text(
        f"CREATE FUNCTION public.{fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'simulated link failure' USING ERRCODE = 'P0001'; END $$"
      )
    )
    await session.execute(
      text(
        f"CREATE TRIGGER {fn} BEFORE INSERT OR UPDATE ON public.depreciation_schedules FOR EACH ROW"
        + f" WHEN (NEW.asset_id = '{asset_id}'::uuid) EXECUTE FUNCTION public.{fn}()"
      )
    )
    try:
      await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id), "simulated link failure")
    finally:
      await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON public.depreciation_schedules"))
      await session.execute(text(f"DROP FUNCTION IF EXISTS public.{fn}()"))

    # No posted voucher without its link: the entry is still a draft, the sequence did not move, and there is no
    # schedule row.
    assert await entry_state(session, entry_id) == {"status": "draft", "voucher_number": 0}
    assert await last_voucher_number(session, seed) == before
    assert await schedule_rows(session, asset_id) == []

    # And the same draft posts cleanly once the fault is gone.
    row = await commit_depreciation(session, seed, asset_id, entry_id)
    assert row["voucher_number"] == before + 1

  async def test_a_balance_failure_at_commit_after_the_link_is_written_still_leaves_nothing_behind(self, session: AsyncSession) -> None:
    # check_balance_on_post is a constraint trigger, INITIALLY DEFERRED: it fires at COMMIT, later than both the
    # voucher commit and the link write inside the RPC. The test's transaction never commits, so the RPC and the
    # deferred checks (commit_checks, where COMMIT would run them) share one savepoint that the failure rolls back.
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    unbalanced = await insert_depreciation_draft(session, seed, balanced=False)
    before = await last_voucher_number(session, seed)

    # Matched on the message so this cannot pass for an unrelated reason.
    async with refused(session, "is not balanced"):
      await commit_depreciation(session, seed, asset_id, unbalanced)
      await commit_checks(session)

    assert await entry_state(session, unbalanced) == {"status": "draft", "voucher_number": 0}
    assert await schedule_rows(session, asset_id) == []
    assert await last_voucher_number(session, seed) == before

  async def test_refuses_to_post_into_a_period_locked_after_the_draft_was_prepared(self, session: AsyncSession) -> None:
    # Period-lock enforcement is delegated to commit_journal_entry (the lock trigger fires on its draft-to-posted
    # UPDATE). Pinned here because this RPC is the only route a planenlig avskrivning takes to the books.
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seed.fiscal_period_id})

    await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id), "locked/closed fiscal period")

    assert await entry_state(session, entry_id) == {"status": "draft", "voucher_number": 0}
    assert await schedule_rows(session, asset_id) == []

  async def test_only_posts_a_year_end_draft_of_this_company_and_period(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    # 22023 (bad draft: a caller bug) is deliberately NOT the P0002 a missing asset raises (an expected
    # concurrent-delete outcome the engine skips).
    manual_draft = await insert_depreciation_draft(session, seed, source_type="manual")
    assert (await rpc_refusal(commit_depreciation(session, seed, asset_id, manual_draft))).code == "22023"

    other = await seed_company(session)
    foreign_draft = await insert_depreciation_draft(session, other)
    assert (await rpc_refusal(commit_depreciation(session, seed, asset_id, foreign_draft))).code == "22023"
    assert (await entry_state(session, foreign_draft) or {}).get("status") == "draft"

  async def test_refuses_an_amount_that_is_not_what_the_draft_voucher_books(self, session: AsyncSession) -> None:
    # The RPC is independently callable: the register may not record a figure the ledger does not carry.
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed, amount=20000)
    error = await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id, 12345))
    assert error.code == "23514"
    assert error.message == "Planned depreciation 12345 does not match the draft voucher total 20000"
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"
    assert await schedule_rows(session, asset_id) == []

  async def test_rejects_a_non_positive_amount_before_touching_anything(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    assert (await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id, 0))).code == "23514"
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"

  async def test_refuses_a_caller_who_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    outsider = await insert_user(session)

    async with as_user(session, outsider):
      error = await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id))
    assert error.code == "42501"
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"


class TestDeleteNeverPostedAssetDecidesUnderTheAssetRowLock:
  async def test_deletes_a_never_posted_asset_together_with_its_unposted_drafts(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    await insert_unposted_schedule(session, seed, asset_id)

    assert await assets.delete_never_posted_asset(session, seed.company_id, asset_id) == "deleted"
    assert not await asset_exists(session, asset_id)
    assert await schedule_rows(session, asset_id) == []

  async def test_answers_depreciation_posted_disposed_and_not_found_without_deleting_anything(self, session: AsyncSession) -> None:
    posted = await seed_posted_depreciation(session)
    assert await assets.delete_never_posted_asset(session, posted.seed.company_id, posted.asset_id) == "depreciation_posted"
    assert await asset_exists(session, posted.asset_id)
    assert len(await schedule_rows(session, posted.asset_id)) == 1

    seed = await seed_company(session)
    disposed_id = await insert_asset(session, seed, disposed=True)
    assert await assets.delete_never_posted_asset(session, seed.company_id, disposed_id) == "disposed"
    assert await asset_exists(session, disposed_id)

    # Right asset, wrong company: indistinguishable from a missing row.
    assert await assets.delete_never_posted_asset(session, seed.company_id, posted.asset_id) == "not_found"
    assert await asset_exists(session, posted.asset_id)

  async def test_runs_as_the_caller_a_member_deletes_an_outsider_sees_nothing_to_delete(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    outsider = await insert_user(session)

    async with as_user(session, outsider):
      assert await assets.delete_never_posted_asset(session, seed.company_id, asset_id) == "not_found"
    assert await asset_exists(session, asset_id)

    async with as_user(session, seed.user_id, seed.company_id):
      assert await assets.delete_never_posted_asset(session, seed.company_id, asset_id) == "deleted"
      assert not await asset_exists(session, asset_id)


class TestADepreciationVoucherStaysUndeletable:
  async def test_delete_last_voucher_is_refused_by_the_foreign_key_and_nothing_in_the_series_changes(self, session: AsyncSession) -> None:
    # The refusal is the RESTRICT foreign key firing at the DELETE, so nothing has been removed when it raises.
    # lib/errors/get-error-message.ts maps this exact constraint to a Swedish message; if the constraint is ever
    # renamed, both must change.
    posted = await seed_posted_depreciation(session)
    sequence_before = await last_voucher_number(session, posted.seed)

    async with as_user(session, posted.seed.user_id, posted.seed.company_id):
      error = await rpc_refusal(journal_rpc.delete_last_voucher(session, posted.seed.company_id, posted.entry_id))

    assert error.code == "23503"
    cause: Any = error.__cause__
    driver = cause.orig.__cause__ if cause is not None and cause.orig is not None else None
    assert getattr(driver, "constraint_name", None) == "depreciation_schedules_journal_entry_id_fkey"
    assert '"depreciation_schedules_journal_entry_id_fkey"' in error.message

    assert await entry_state(session, posted.entry_id) == {"status": "posted", "voucher_number": posted.voucher_number}
    rows = await schedule_rows(session, posted.asset_id)
    assert len(rows) == 1
    assert rows[0]["journal_entry_id"] == posted.entry_id
    assert rows[0]["posted_at"] is not None
    assert await last_voucher_number(session, posted.seed) == sequence_before
    audit = (
      await session.execute(
        text("SELECT 1 FROM audit_log WHERE record_id = :id AND table_name = 'journal_entries' AND action = 'DELETE'"), {"id": posted.entry_id}
      )
    ).first()
    assert audit is None

  async def test_a_posted_row_cannot_be_un_posted_by_update_to_get_around_the_delete_guard(self, session: AsyncSession) -> None:
    # Null the link, then delete: that would sidestep the BEFORE DELETE guard. enforce_depreciation_schedule_immutability
    # is what refuses the first step.
    posted = await seed_posted_depreciation(session)
    async with refused(session) as r:
      await session.execute(text("UPDATE depreciation_schedules SET journal_entry_id = NULL, posted_at = NULL WHERE id = :id"), {"id": posted.schedule_id})
    assert r.sqlstate == "23514"
    assert (await schedule_rows(session, posted.asset_id))[0]["journal_entry_id"] == posted.entry_id

  async def test_the_allow_delete_window_makes_a_posted_row_neither_editable_nor_unlinkable(self, session: AsyncSession) -> None:
    # The flag bypasses the DELETE guard for tenant teardown and nothing else. The window is a savepoint here (a
    # transaction-local set_config inside it is reverted with it).
    posted = await seed_posted_depreciation(session)
    window = await session.begin_nested()
    await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
    async with refused(session) as edit:
      await session.execute(text("UPDATE depreciation_schedules SET planned_depreciation = 1 WHERE id = :id"), {"id": posted.schedule_id})
    assert edit.sqlstate == "23514"
    async with refused(session) as unlink:
      await session.execute(text("UPDATE depreciation_schedules SET journal_entry_id = NULL, posted_at = NULL WHERE id = :id"), {"id": posted.schedule_id})
    assert unlink.sqlstate == "23514"
    await window.rollback()
    row = (await schedule_rows(session, posted.asset_id))[0]
    assert row["journal_entry_id"] == posted.entry_id
    assert row["planned_depreciation"] == 20000


# ── Two real connections ─────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "asset_depreciation_atomic") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_asset_depreciation_atomic", pool_size=4, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


async def committed[T](engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
  """Run `fn` in a transaction of its own and commit it (the TS's pool queries, each autocommitted)."""
  async with AsyncSession(engine, expire_on_commit=False) as s:
    result = await fn(s)
    await s.commit()
  return result


async def read[T](engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
  async with AsyncSession(engine, expire_on_commit=False) as s:
    return await fn(s)


async def backend_pid(session: AsyncSession) -> int:
  return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def wait_until_blocked_on_lock(engine: AsyncEngine, pid: int) -> None:
  """Poll until the backend is parked on a heavyweight lock: a deterministic 'it is blocked' signal, where a sleep
  would only be a guess."""
  async with AsyncSession(engine) as probe:
    for _ in range(150):
      wait = (await probe.execute(text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :p"), {"p": pid})).scalar_one_or_none()
      await probe.rollback()
      if wait == "Lock":
        return
      await asyncio.sleep(0.02)
  raise AssertionError(f"Backend {pid} never blocked on a lock after 3000ms")


async def seed_draft(engine: AsyncEngine) -> tuple[Seeded, UUID, UUID]:
  async def go(s: AsyncSession) -> tuple[Seeded, UUID, UUID]:
    seed = await seed_company(s)
    asset_id = await insert_asset(s, seed)
    return seed, asset_id, await insert_depreciation_draft(s, seed)

  return await committed(engine, go)


async def guarded(session: AsyncSession) -> None:
  """A wrong lock order fails the test instead of hanging it."""
  await session.execute(text("SET LOCAL statement_timeout = '8s'"))


EDIT_SQL = text("UPDATE assets SET opening_accumulated_depreciation = :amount, opening_depreciation_date = CAST(CAST(:d AS text) AS date) WHERE id = :id")


class TestAllowDeleteWindowOnARealConnection:
  async def test_lets_a_teardown_through_inside_the_gnubok_allow_delete_window_and_the_flag_does_not_outlive_it(self, engine: AsyncEngine) -> None:
    async def go(s: AsyncSession) -> Posted:
      return await seed_posted_depreciation(s)

    posted = await committed(engine, go)
    async with engine.connect() as client:
      await client.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
      # The cascade from the asset is the path a tenant teardown takes.
      await client.execute(text("DELETE FROM assets WHERE id = :id"), {"id": posted.asset_id})
      inside = (await client.execute(text("SELECT 1 FROM depreciation_schedules WHERE asset_id = :id"), {"id": posted.asset_id})).first()
      assert inside is None
      await client.rollback()

      # Transaction-local: the same connection, one statement later, is refused again. A flag that leaked would
      # unlock every later caller that happens to draw this pooled connection.
      with pytest.raises(Exception) as raised:
        await client.execute(text("DELETE FROM assets WHERE id = :id"), {"id": posted.asset_id})
      assert getattr(raised.value.orig.__cause__, "sqlstate", None) == "23514"  # type: ignore[attr-defined]
      await client.rollback()

    assert await read(engine, lambda s: asset_exists(s, posted.asset_id))


class TestPostingAndDeletingTheSameAssetSerialiseOnItsRowLock:
  async def test_poster_first_the_delete_waits_then_refuses_because_the_row_is_now_posted(self, engine: AsyncEngine) -> None:
    seed, asset_id, entry_id = await seed_draft(engine)
    async with AsyncSession(engine, expire_on_commit=False) as poster, AsyncSession(engine, expire_on_commit=False) as deleter:
      await guarded(deleter)
      await commit_depreciation(poster, seed, asset_id, entry_id)
      # Posted but NOT committed: invisible to everyone else. This is the exact instant the old check-then-delete read
      # "no posted rows".
      pid = await backend_pid(deleter)
      pending = asyncio.create_task(assets.delete_never_posted_asset(deleter, seed.company_id, asset_id))
      await wait_until_blocked_on_lock(engine, pid)

      await poster.commit()
      assert await pending == "depreciation_posted"
      await deleter.commit()

    assert await read(engine, lambda s: asset_exists(s, asset_id))
    schedules = await read(engine, lambda s: schedule_rows(s, asset_id))
    assert len(schedules) == 1
    assert schedules[0]["journal_entry_id"] == entry_id
    assert (await read(engine, lambda s: entry_state(s, entry_id)) or {}).get("status") == "posted"

  async def test_deleter_first_the_posting_waits_then_finds_no_asset_and_posts_no_voucher(self, engine: AsyncEngine) -> None:
    seed, asset_id, entry_id = await seed_draft(engine)
    before = await read(engine, lambda s: last_voucher_number(s, seed))
    async with AsyncSession(engine, expire_on_commit=False) as poster, AsyncSession(engine, expire_on_commit=False) as deleter:
      await guarded(poster)
      assert await assets.delete_never_posted_asset(deleter, seed.company_id, asset_id) == "deleted"

      pid = await backend_pid(poster)
      pending = asyncio.create_task(commit_depreciation(poster, seed, asset_id, entry_id))
      await wait_until_blocked_on_lock(engine, pid)

      await deleter.commit()
      with pytest.raises(RpcError) as raised:
        await pending
      assert raised.value.code == "P0002"
      await poster.rollback()

    # No stray voucher: the draft never posted and no number was burned.
    assert not await read(engine, lambda s: asset_exists(s, asset_id))
    assert (await read(engine, lambda s: entry_state(s, entry_id)) or {}).get("status") == "draft"
    assert await read(engine, lambda s: last_voucher_number(s, seed)) == before


class TestOpeningEditsAndDepreciationPostingShareTheAssetRowLock:
  async def test_poster_first_the_opening_edit_waits_and_is_refused_after_the_voucher_posts(self, engine: AsyncEngine) -> None:
    seed, asset_id, entry_id = await seed_draft(engine)
    async with AsyncSession(engine, expire_on_commit=False) as poster, AsyncSession(engine, expire_on_commit=False) as editor:
      await guarded(editor)
      await commit_with_opening(poster, seed, asset_id, entry_id, 0, None)
      pid = await backend_pid(editor)
      pending = asyncio.create_task(editor.execute(EDIT_SQL, {"id": asset_id, "amount": 1000, "d": "2026-03-31"}))
      await wait_until_blocked_on_lock(engine, pid)
      await poster.commit()
      with pytest.raises(Exception) as raised:
        await pending
      driver = raised.value.orig.__cause__  # type: ignore[attr-defined]
      assert (getattr(driver, "sqlstate", None), getattr(driver, "message", None)) == ("PT409", "ASSET_CORRECTION_BLOCKED")
      await editor.rollback()

    opening = await read(engine, lambda s: s.execute(text("SELECT opening_accumulated_depreciation FROM assets WHERE id = :id"), {"id": asset_id}))
    assert opening.scalar_one() == 0
    assert (await read(engine, lambda s: entry_state(s, entry_id)) or {}).get("status") == "posted"
    assert len(await read(engine, lambda s: schedule_rows(s, asset_id))) == 1

  @pytest.mark.parametrize(("amount", "opening_date"), [(2000, "2026-03-31"), (1000, "2026-06-30")])
  async def test_editor_first_posting_refuses_a_stale_opening_snapshot(self, engine: AsyncEngine, amount: int, opening_date: str) -> None:
    async def go(s: AsyncSession) -> tuple[Seeded, UUID, UUID]:
      seed = await seed_company(s)
      asset_id = await insert_asset(s, seed)
      await s.execute(EDIT_SQL, {"id": asset_id, "amount": 1000, "d": "2026-03-31"})
      return seed, asset_id, await insert_depreciation_draft(s, seed)

    seed, asset_id, entry_id = await committed(engine, go)
    before = await read(engine, lambda s: last_voucher_number(s, seed))
    async with AsyncSession(engine, expire_on_commit=False) as editor, AsyncSession(engine, expire_on_commit=False) as poster:
      await guarded(poster)
      await editor.execute(EDIT_SQL, {"id": asset_id, "amount": amount, "d": opening_date})
      pid = await backend_pid(poster)
      pending = asyncio.create_task(commit_with_opening(poster, seed, asset_id, entry_id, 1000, "2026-03-31"))
      await wait_until_blocked_on_lock(engine, pid)
      await editor.commit()
      with pytest.raises(RpcError) as raised:
        await pending
      assert (raised.value.code, raised.value.message) == ("PT409", "ASSET_OPENING_CHANGED")
      await poster.rollback()

    assert (await read(engine, lambda s: entry_state(s, entry_id)) or {}).get("status") == "draft"
    assert await read(engine, lambda s: schedule_rows(s, asset_id)) == []
    assert await read(engine, lambda s: last_voucher_number(s, seed)) == before
    # A fresh snapshot can post; the refused attempt consumed no voucher number.
    await committed(engine, lambda s: commit_with_opening(s, seed, asset_id, entry_id, amount, opening_date))
    assert (await read(engine, lambda s: entry_state(s, entry_id)) or {}).get("status") == "posted"
    assert await read(engine, lambda s: last_voucher_number(s, seed)) == before + 1

  async def test_a_zero_opening_snapshot_cannot_post_for_a_migrated_asset(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    await session.execute(EDIT_SQL, {"id": asset_id, "amount": 1000, "d": "2026-03-31"})
    entry_id = await insert_depreciation_draft(session, seed)
    error = await rpc_refusal(commit_depreciation(session, seed, asset_id, entry_id))
    assert (error.code, error.message) == ("PT409", "ASSET_OPENING_CHANGED")
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"
    assert await schedule_rows(session, asset_id) == []

  async def test_the_call_without_an_opening_snapshot_is_gone(self, session: AsyncSession) -> None:
    # Migration 20261012100800 dropped the 7-argument wrapper: the old call shape must not post with opening 0.
    parameters = inspect.signature(assets.commit_asset_depreciation).parameters
    assert [name for name in ("expected_opening_amount", "expected_opening_date") if parameters[name].default is not inspect.Parameter.empty] == []
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    with pytest.raises(TypeError):
      await assets.commit_asset_depreciation(session, seed.company_id, str(asset_id), str(entry_id), str(seed.fiscal_period_id), 20000)  # type: ignore[call-arg]
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"
    assert await schedule_rows(session, asset_id) == []

  async def test_the_snapshot_aware_rpc_retains_the_company_authorization_gate(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    outsider = await insert_user(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    async with as_user(session, outsider):
      error = await rpc_refusal(commit_with_opening(session, seed, asset_id, entry_id, 0, None))
    assert error.code == "42501"
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"


async def insert_component(session: AsyncSession, seed: Seeded, asset_id: UUID, name: str, cost: int) -> str:
  component_id = str(uuid4())
  await session.execute(
    text("""
      INSERT INTO asset_components (id, user_id, company_id, asset_id, name, cost, salvage_value, useful_life_months, acquisition_date)
      VALUES (:id, :u, :c, :a, :n, :cost, 0, 60, '2026-01-01')
    """),
    {"id": component_id, "u": seed.user_id, "c": seed.company_id, "a": asset_id, "n": name, "cost": cost},
  )
  return component_id


async def stored_split(session: AsyncSession, schedule_id: UUID) -> dict[str, int]:
  rows = await session.execute(text("SELECT component_id::text, amount FROM depreciation_schedule_components WHERE schedule_id = :s"), {"s": schedule_id})
  return {component_id: int(amount) for component_id, amount in rows}


class TestTheComponentSplit:
  """The f55bc8614 bodies of the two RPCs (migration 20261031200101): p_components, depreciation_schedule_components
  and what counts as "reached the books". Accounted pins them in asset-components.pg.test.ts (assets.tests.02)."""

  async def _seed(self, session: AsyncSession) -> tuple[Seeded, UUID, UUID, str, str]:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    frame = await insert_component(session, seed, asset_id, "Stomme", 60000)
    roof = await insert_component(session, seed, asset_id, "Tak", 40000)
    return seed, asset_id, await insert_depreciation_draft(session, seed), frame, roof

  async def _commit(self, session: AsyncSession, seed: Seeded, asset_id: UUID, entry_id: UUID, components: Any) -> dict[str, Any]:
    rows = await assets.commit_asset_depreciation(
      session, seed.company_id, str(asset_id), str(entry_id), str(seed.fiscal_period_id), 20000, 0, None, components
    )
    return rows[0]

  async def test_stores_the_split_and_replaces_the_one_an_adopted_unposted_row_carried(self, session: AsyncSession) -> None:
    seed, asset_id, entry_id, frame, roof = await self._seed(session)
    stale = await insert_unposted_schedule(session, seed, asset_id)
    await session.execute(
      text("INSERT INTO depreciation_schedule_components (schedule_id, component_id, company_id, amount) VALUES (:s, CAST(:k AS uuid), :c, 1)"),
      {"s": stale, "k": frame, "c": seed.company_id},
    )
    row = await self._commit(session, seed, asset_id, entry_id, [{"component_id": frame, "amount": 12000}, {"component_id": roof, "amount": 8000}])
    await commit_checks(session)
    assert row["schedule_id"] == stale
    assert await stored_split(session, stale) == {frame: 12000, roof: 8000}

  async def test_refuses_a_split_that_does_not_cover_the_active_components_or_the_voucher(self, session: AsyncSession) -> None:
    seed, asset_id, entry_id, frame, roof = await self._seed(session)
    both = [{"component_id": frame, "amount": 12000}, {"component_id": roof, "amount": 8000}]
    for components, expected in (
      (None, ("PT409", "ASSET_COMPONENTS_CHANGED")),
      (both[:1], ("PT409", "ASSET_COMPONENTS_CHANGED")),
      ([both[0], {**both[1], "expected_opening_amount": 5}], ("PT409", "ASSET_OPENING_CHANGED")),
      ([both[0], {**both[1], "amount": -1}], ("22023", "Invalid component split")),
    ):
      error = await rpc_refusal(self._commit(session, seed, asset_id, entry_id, components))
      assert (error.code, error.message) == expected
    assert (await rpc_refusal(self._commit(session, seed, asset_id, entry_id, [both[0], {**both[1], "amount": 7000}]))).code == "23514"
    assert (await entry_state(session, entry_id) or {}).get("status") == "draft"
    assert await schedule_rows(session, asset_id) == []

  async def test_refuses_a_split_for_an_asset_without_components(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_depreciation_draft(session, seed)
    error = await rpc_refusal(self._commit(session, seed, asset_id, entry_id, [{"component_id": str(uuid4()), "amount": 20000}]))
    assert (error.code, error.message) == ("PT409", "ASSET_COMPONENTS_CHANGED")

  @pytest.mark.parametrize("trace", ["replaced component", "nedskrivning"])
  async def test_the_delete_answers_depreciation_posted_once_a_replacement_or_a_nedskrivning_has_a_voucher(self, session: AsyncSession, trace: str) -> None:
    seed = await seed_company(session)
    asset_id = await insert_asset(session, seed)
    entry_id = await insert_posted_journal_entry(session, seed, voucher_number=1, entry_date=date(2026, 6, 30))
    if trace == "nedskrivning":
      await session.execute(
        text("""
          INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, kind, adjustment_date, fiscal_period_id, amount, reason,
                                               expense_account, accumulated_account, journal_entry_id)
          VALUES (:u, :c, :a, 'impairment', '2026-06-30', :fp, 1000, 'Nedskrivning', '7730', '1218', :e)
        """),
        {"u": seed.user_id, "c": seed.company_id, "a": asset_id, "fp": seed.fiscal_period_id, "e": entry_id},
      )
    else:
      component_id = await insert_component(session, seed, asset_id, "Maskin", 100000)
      # As commit_asset_component_replacement derecognises, past guard_asset_components.
      await session.execute(text("SELECT set_config('gnubok.asset_component_derecognition', 'on', true)"))
      await session.execute(
        text("UPDATE asset_components SET derecognised_at = '2026-06-30', derecognition_journal_entry_id = :e WHERE id = CAST(:id AS uuid)"),
        {"e": entry_id, "id": component_id},
      )
    assert await assets.delete_never_posted_asset(session, seed.company_id, asset_id) == "depreciation_posted"
    assert await asset_exists(session, asset_id)
