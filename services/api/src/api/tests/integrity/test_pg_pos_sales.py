"""Port of tests/pg/pos-sales.pg.test.ts: the POS sales migrations (20261011203000_pos_sales.sql: one live connection per
venue, one row per business day, a booked day frozen and its voucher link held; 20261011203100: the pos_daily_sales
source type and the one-live-voucher-per-day index the booking race relies on).

Accounted's RLS SELECT policies are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2). Dropped
under PLAN 4.1 step 4 (no roles or grants in Fortknox, as tests/integrity/test_pg_credential_columns.py): the column
grant half of 'never shows a member the connection handle' (the read side moves to the pos response schemas, which
must never serialize connection_handle, FOLLOWUPS) and all of 'writes nothing as a member' (grants and anon privileges
only). The server read of the handle is kept. 'The server path is held to the same rule' is the same statement here:
Fortknox has one database role, so the frozen-column loop already runs as the server.
"""

import itertools
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.platform import PosConnection, PosSalesDay
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_voucher_numbers = itertools.count(1)


def handle() -> str:
  return f"pos_{uuid4().hex}{uuid4().hex}"


async def insert_connection(session: AsyncSession, company_id: UUID, *, venue_ref: str | None = None, status: str = "active") -> UUID:
  async with session.begin_nested():
    return await scalar(
      session,
      """
      INSERT INTO pos_connections
        (company_id, provider, provider_name, venue_ref, venue_name, connection_handle, status, sync_from, ended_at)
      VALUES (:c, 'heynow', 'Heynow', :venue, 'Restaurang Test', :handle, :status, DATE '2026-09-30',
              CASE WHEN CAST(:status AS text) = 'disconnected' THEN now() END)
      RETURNING id
      """,
      c=company_id,
      venue=venue_ref or str(uuid4())[:16],
      handle=None if status == "disconnected" else handle(),
      status=status,
    )


async def insert_day(session: AsyncSession, company_id: UUID, connection_id: UUID, business_date: date) -> UUID:
  async with session.begin_nested():
    return await scalar(
      session,
      """
      INSERT INTO pos_sales_days
        (company_id, connection_id, business_date, status, gross, net, vat, day,
         raw_body, raw_content_type, raw_sha256, fetched_at)
      VALUES (:c, :conn, :d, 'ready', 112, 100, 12, jsonb_build_object('businessDate', CAST(:d AS date)),
              '{"receipts":[]}', 'application/json', repeat('a', 64), now())
      RETURNING id
      """,
      c=company_id,
      conn=connection_id,
      d=business_date,
    )


async def posted_day_voucher(session: AsyncSession, seed: Seeded, day_id: UUID) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seed,
    voucher_number=next(_voucher_numbers),
    entry_date=date(2026, 9, 30),
    voucher_series="F",
    source_type="pos_daily_sales",
    source_id=day_id,
    description="Dagskassa 2026-09-30 Restaurang Test (Heynow)",
    lines=(Line("1686", debit_amount=112), Line("3002", credit_amount=100), Line("2621", credit_amount=12)),
  )


async def draft_day_voucher(session: AsyncSession, seed: Seeded, day_id: UUID, *, voucher_series: str = "A") -> UUID:
  async with session.begin_nested():
    return await insert_draft_journal_entry(session, seed, source_type="pos_daily_sales", source_id=day_id, voucher_series=voucher_series)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def expect_refused(session: AsyncSession, sql: str, sqlstate: str, **params: Any) -> None:
  async with refused(session) as refusal:
    await session.execute(text(sql), params)
  assert refusal.sqlstate == sqlstate, (sql, refusal.message)


class TestWhatAMemberMayDo:
  async def test_reads_its_own_companys_connections_and_days_never_another_companys(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    viewer_a = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer_a, "viewer")
    connection_a = await insert_connection(session, a.company_id)
    connection_b = await insert_connection(session, b.company_id)
    day_a = await insert_day(session, a.company_id, connection_a, date(2026, 9, 30))
    day_b = await insert_day(session, b.company_id, connection_b, date(2026, 9, 30))

    for user_id in (a.user_id, viewer_a):
      async with company_scope(session, user_id, a.company_id):
        connections = list((await session.execute(select(PosConnection.id))).scalars())
        days = list((await session.execute(select(PosSalesDay.id))).scalars())
      assert connection_a in connections
      assert connection_b not in connections
      assert day_a in days
      assert day_b not in days
    async with company_scope(session, b.user_id, b.company_id):
      other = list((await session.execute(select(PosSalesDay.id))).scalars())
    assert day_a not in other

  async def test_the_server_reads_the_connection_handle(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    connection_a = await insert_connection(session, a.company_id)
    stored = await scalar(session, "SELECT connection_handle FROM pos_connections WHERE id = :id", id=connection_a)
    assert stored.startswith("pos_")


class TestOneLiveConnectionPerVenue:
  async def test_refuses_a_second_live_connection_to_the_same_venue_and_allows_one_after_the_first_ended(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    venue_ref = f"venue-{str(uuid4())[:8]}"
    first = await insert_connection(session, s.company_id, venue_ref=venue_ref)
    async with refused(session) as refusal:
      await insert_connection(session, s.company_id, venue_ref=venue_ref)
    assert refusal.sqlstate == "23505"
    await run(
      session,
      "UPDATE pos_connections SET status = 'disconnected', ended_at = now(), connection_handle = NULL WHERE id = :id",
      id=first,
    )
    assert isinstance(await insert_connection(session, s.company_id, venue_ref=venue_ref), UUID)

  async def test_keeps_status_end_time_and_handle_consistent(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    connection_id = await insert_connection(session, s.company_id)
    # Active needs a handle; ended iff disconnected.
    await expect_refused(session, "UPDATE pos_connections SET connection_handle = NULL WHERE id = :id", "23514", id=connection_id)
    await expect_refused(session, "UPDATE pos_connections SET status = 'disconnected' WHERE id = :id", "23514", id=connection_id)
    await expect_refused(session, "UPDATE pos_connections SET ended_at = now() WHERE id = :id", "23514", id=connection_id)
    await expect_refused(session, "UPDATE pos_connections SET route = 'direct' WHERE id = :id", "23514", id=connection_id)


@pytest_asyncio.fixture
async def day_seed(session: AsyncSession) -> tuple[Seeded, UUID]:
  seed = await seed_company(session)
  return seed, await insert_connection(session, seed.company_id)


class TestOneRowPerDayFrozenOnceBooked:
  async def test_holds_one_row_per_connection_and_business_day(self, session: AsyncSession, day_seed: tuple[Seeded, UUID]) -> None:
    seed, connection_id = day_seed
    await insert_day(session, seed.company_id, connection_id, date(2026, 9, 1))
    async with refused(session) as refusal:
      await insert_day(session, seed.company_id, connection_id, date(2026, 9, 1))
    assert refusal.sqlstate == "23505"

  async def test_never_marks_a_day_booked_without_saying_when(self, session: AsyncSession, day_seed: tuple[Seeded, UUID]) -> None:
    seed, connection_id = day_seed
    day_id = await insert_day(session, seed.company_id, connection_id, date(2026, 9, 2))
    await expect_refused(session, "UPDATE pos_sales_days SET status = 'booked' WHERE id = :id", "23514", id=day_id)

  async def test_freezes_what_a_booked_day_was_booked_from_and_lets_the_review_fields_move(self, session: AsyncSession, day_seed: tuple[Seeded, UUID]) -> None:
    seed, connection_id = day_seed
    day_id = await insert_day(session, seed.company_id, connection_id, date(2026, 9, 30))
    voucher_id = await posted_day_voucher(session, seed, day_id)
    await run(
      session,
      "UPDATE pos_sales_days SET journal_entry_id = :je, status = 'booked', booked_at = now(), booked_by = :u WHERE id = :id",
      id=day_id,
      je=voucher_id,
      u=seed.user_id,
    )

    frozen: list[tuple[str, str, str]] = [
      ("day", '{"businessDate":"2026-09-30","changed":true}', "jsonb"),
      ("raw_body", '{"receipts":[1]}', "text"),
      ("raw_sha256", "b" * 64, "text"),
      ("gross", "999", "numeric"),
      ("net", "1", "numeric"),
      ("vat", "1", "numeric"),
      ("tips", "5", "numeric"),
      ("tenders", '[{"kind":"cash"}]', "jsonb"),
      ("vat_groups", '[{"ratePercent":12}]', "jsonb"),
      ("business_date", "2026-09-29", "date"),
    ]
    for column, value, cast in frozen:
      await expect_refused(session, f"UPDATE pos_sales_days SET {column} = CAST(CAST(:v AS text) AS {cast}) WHERE id = :id", "23514", id=day_id, v=value)

    # A later fetch that answered something else only flags the day.
    await run(
      session,
      """
      UPDATE pos_sales_days
         SET changed_after_booking = true, latest_raw_sha256 = repeat('c', 64), latest_fetched_at = now(),
             fetch_count = fetch_count + 1, review_reasons = '[]'
       WHERE id = :id
      """,
      id=day_id,
    )
    row = (
      (
        await session.execute(
          text("SELECT gross::float8 AS gross, raw_sha256, changed_after_booking, journal_entry_id FROM pos_sales_days WHERE id = :id"),
          {"id": day_id},
        )
      )
      .mappings()
      .one()
    )
    assert dict(row) == {"gross": 112, "raw_sha256": "a" * 64, "changed_after_booking": True, "journal_entry_id": voucher_id}

  async def test_keeps_the_link_to_a_posted_voucher_no_relinking_no_unlinking(self, session: AsyncSession, day_seed: tuple[Seeded, UUID]) -> None:
    seed, connection_id = day_seed
    day_id = await insert_day(session, seed.company_id, connection_id, date(2026, 9, 28))
    voucher_id = await posted_day_voucher(session, seed, day_id)
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = :je, status = 'booked', booked_at = now() WHERE id = :id", id=day_id, je=voucher_id)
    other_day = await insert_day(session, seed.company_id, connection_id, date(2026, 9, 27))
    other_voucher = await posted_day_voucher(session, seed, other_day)
    await expect_refused(session, "UPDATE pos_sales_days SET journal_entry_id = :je WHERE id = :id", "23514", id=day_id, je=other_voucher)
    await expect_refused(session, "UPDATE pos_sales_days SET journal_entry_id = NULL WHERE id = :id", "23514", id=day_id)

  async def test_releases_the_claim_of_a_booking_that_did_not_commit(self, session: AsyncSession, day_seed: tuple[Seeded, UUID]) -> None:
    # book-day.ts claims the row with the draft before the commit and, when the commit fails, unlinks it and cancels
    # the draft.
    seed, connection_id = day_seed
    day_id = await insert_day(session, seed.company_id, connection_id, date(2026, 9, 26))
    draft_id = await draft_day_voucher(session, seed, day_id, voucher_series="F")
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = :je WHERE id = :id", id=day_id, je=draft_id)
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = NULL WHERE id = :id", id=day_id)
    await run(session, "UPDATE journal_entries SET status = 'cancelled' WHERE id = :id", id=draft_id)
    # And the day can be booked again.
    retry = await draft_day_voucher(session, seed, day_id, voucher_series="F")
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = :je WHERE id = :id", id=day_id, je=retry)
    assert await scalar(session, "SELECT journal_entry_id FROM pos_sales_days WHERE id = :id", id=day_id) == retry


class TestThePosDailySalesSourceType:
  async def test_allows_one_live_voucher_per_day_a_draft_or_a_posted_one_blocks_the_next_a_cancelled_one_does_not(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    day_id = uuid4()
    draft = await draft_day_voucher(session, seed, day_id)
    async with refused(session) as refusal:
      await draft_day_voucher(session, seed, day_id)
    assert refusal.sqlstate == "23505"
    await run(session, "UPDATE journal_entries SET status = 'cancelled' WHERE id = :id", id=draft)
    await posted_day_voucher(session, seed, day_id)
    async with refused(session) as refusal:
      await draft_day_voucher(session, seed, day_id)
    assert refusal.sqlstate == "23505"
    # Another source type pointing at the same id is not a second day voucher.
    async with session.begin_nested():
      assert isinstance(await insert_draft_journal_entry(session, seed, source_type="manual", source_id=day_id), UUID)
    # Nor is the same day id in another company.
    other = await seed_company(session)
    assert isinstance(await draft_day_voucher(session, other, day_id), UUID)
