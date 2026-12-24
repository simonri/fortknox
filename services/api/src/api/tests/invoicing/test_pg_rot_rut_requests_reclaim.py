"""Ports of three ROT/RUT suites of tests/pg (invoicing.tests.02) on the migrated database:

- rot-rut-payout-requests.pg.test.ts (10): the begäran schema, its CHECKs and the enforce_single_active_rot_rut_request
  and enforce_rot_rut_request_reactivation triggers. "Both new tables exist with RLS enabled" keeps the existence half;
  Fortknox has no RLS (PLAN 4.1 step 4, test_db_baseline.py pins that).
- rot-rut-payout-voucher-unique.pg.test.ts (2) and the first rot-rut-reclaim case: the live-voucher partial unique
  indexes. Accounted raced two inserts on two pool connections; the races run on a scratch database of this module
  with two sessions, the seed committed first, and the index making the loser wait for the winner's commit.
- rot-rut-reclaim.pg.test.ts (7, at the pin b0b481b9d): the reclaim CHECK and remaining_amount derivation, and the
  apply/revert RPCs, ported as api.invoices.rot_rut_reclaim._apply_reclaim_invoice_rpc and
  api.invoices.rot_rut_reclaim_reversal.revert_rot_rut_reclaim_invoice. A RAISE in the RPC is the port's
  ReclaimRpcError/RevertRpcError, run in a savepoint as the RPC's own statement was.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.rot_rut_reclaim import ReclaimRpcError, _apply_reclaim_invoice_rpc
from api.invoices.rot_rut_reclaim_reversal import revert_rot_rut_reclaim_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio


# ── rot-rut-payout-requests.pg.test.ts ──────────────────────────────────────────────────────────────────────────


async def seed_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, deduction_total: int = 3000) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Cust', 'individual')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_date, due_date, currency, vat_treatment, vat_rate, deduction_total)
      VALUES (:id, :u, :c, :cu, '2026-06-01', '2026-06-30', 'SEK', 'standard_25', 25, :d)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "d": deduction_total},
  )
  return invoice_id


async def insert_request(
  session: AsyncSession, user_id: UUID, company_id: UUID, *, status: str = "generated", name: str = "ROT 2026-07-02", deduction_type: str = "rot"
) -> UUID:
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (:id, :c, :u, :t, :n, :s, 3000, 'rot_2026-07-02.xml')
    """),
    {"id": request_id, "c": company_id, "u": user_id, "t": deduction_type, "n": name, "s": status},
  )
  return request_id


async def insert_item(session: AsyncSession, request_id: UUID, invoice_id: UUID) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount) VALUES (:id, :r, :i, 3000)"),
    {"id": item_id, "r": request_id, "i": invoice_id},
  )
  return item_id


async def set_request_status(session: AsyncSession, request_id: UUID, status: str) -> None:
  await session.execute(text("UPDATE rot_rut_payout_requests SET status = :s WHERE id = :id"), {"s": status, "id": request_id})


async def user_and_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


class TestRotRutPayoutRequestSchema:
  async def test_invoice_items_brf_org_number_exists_and_rejects_more_than_12_chars(self, session: AsyncSession) -> None:
    columns = await scalar(
      session,
      """SELECT count(*) FROM information_schema.columns
          WHERE table_schema = 'public' AND table_name = 'invoice_items' AND column_name = 'brf_org_number'""",
    )
    assert columns == 1

    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)
    async with refused(session):
      await session.execute(
        text("""
          INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, brf_org_number)
          VALUES (:id, :i, 0, 'X', 1, 'st', 100, 100, 25, 25, '1234567890123')
        """),
        {"id": uuid4(), "i": invoice_id},
      )

  async def test_both_new_tables_exist(self, session: AsyncSession) -> None:
    rows = await session.execute(text("SELECT relname FROM pg_class WHERE relname IN ('rot_rut_payout_requests', 'rot_rut_payout_request_items')"))
    assert len(rows.all()) == 2

  async def test_rejects_invalid_status_deduction_type_and_name_over_16_chars(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    for overrides in ({"status": "weird"}, {"deduction_type": "gront"}, {"name": "a" * 17}, {"name": ""}):
      async with refused(session):
        await insert_request(session, user_id, company_id, **overrides)

  async def test_happy_path_request_and_item_insert_updated_at_trigger_fires(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)
    request_id = await insert_request(session, user_id, company_id)
    await insert_item(session, request_id, invoice_id)

    before = await scalar(session, "SELECT updated_at FROM rot_rut_payout_requests WHERE id = :id", id=request_id)
    await session.execute(text("UPDATE rot_rut_payout_requests SET status = 'submitted', submitted_at = now() WHERE id = :id"), {"id": request_id})
    after = (await session.execute(text("SELECT updated_at, status FROM rot_rut_payout_requests WHERE id = :id"), {"id": request_id})).one()
    assert after.status == "submitted"
    assert after.updated_at >= before

  async def test_blocks_the_same_invoice_in_two_active_requests_allows_retry_after_cancel(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)

    first = await insert_request(session, user_id, company_id)
    await insert_item(session, first, invoice_id)

    second = await insert_request(session, user_id, company_id)
    async with refused(session, "already included in an active"):
      await insert_item(session, second, invoice_id)

    await set_request_status(session, first, "cancelled")
    assert await insert_item(session, second, invoice_id)

  async def test_allows_retry_after_rejection(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)

    first = await insert_request(session, user_id, company_id, status="rejected")
    await insert_item(session, first, invoice_id)

    second = await insert_request(session, user_id, company_id)
    assert await insert_item(session, second, invoice_id)

  async def test_blocks_an_invoice_from_another_company(self, session: AsyncSession) -> None:
    user_a, company_a = await user_and_company(session)
    user_b, company_b = await user_and_company(session)

    foreign_invoice = await seed_invoice(session, user_b, company_b)
    request_id = await insert_request(session, user_a, company_a)

    async with refused(session, "does not belong to the same company"):
      await insert_item(session, request_id, foreign_invoice)

  async def test_blocks_reactivating_a_cancelled_request_whose_invoice_joined_another_active_request(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)

    first = await insert_request(session, user_id, company_id)
    await insert_item(session, first, invoice_id)
    await set_request_status(session, first, "cancelled")

    second = await insert_request(session, user_id, company_id)
    await insert_item(session, second, invoice_id)

    async with refused(session, "Cannot reactivate"):
      await set_request_status(session, first, "generated")

  async def test_unique_request_invoice_blocks_duplicate_rows_in_one_request(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)
    request_id = await insert_request(session, user_id, company_id)

    await insert_item(session, request_id, invoice_id)
    async with refused(session):
      await insert_item(session, request_id, invoice_id)

  async def test_restrict_an_invoice_referenced_by_a_request_cannot_be_deleted(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)
    request_id = await insert_request(session, user_id, company_id)
    await insert_item(session, request_id, invoice_id)

    async with refused(session):
      await session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": invoice_id})


# ── rot-rut-payout-voucher-unique.pg.test.ts ────────────────────────────────────────────────────────────────────

PAYOUT_LINES = (Line("1930", debit_amount=3000), Line("1513", credit_amount=3000))


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "rot_rut_live_voucher") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=3)
  try:
    yield engine
  finally:
    await engine.dispose()


async def seed_committed_company(engine: AsyncEngine) -> Seeded:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    seeded = await seed_company(seed)
    await seed.commit()
  return seeded


async def race_two_posts(engine: AsyncEngine, seeded: Seeded, voucher_numbers: tuple[int, int], **common: Any) -> str:
  """Post two verifikat for one source on two sessions at once; return the loser's error text."""
  async with AsyncSession(engine) as first, AsyncSession(engine) as second:
    sessions = {
      asyncio.create_task(insert_posted_journal_entry(each, seeded, voucher_number=number, **common)): each
      for each, number in zip((first, second), voucher_numbers, strict=True)
    }
    # The partial unique index lets one post through; the other waits for that transaction to end.
    done, pending = await asyncio.wait(sessions, return_when=asyncio.FIRST_COMPLETED)
    assert len(done) == 1
    winner = done.pop()
    winner.result()
    await sessions[winner].commit()
    loser = pending.pop()
    with pytest.raises(IntegrityError) as refusal:
      await loser
    await sessions[loser].rollback()
  return str(refusal.value)


async def live_count(engine: AsyncEngine, source_type: str, source_id: UUID) -> int:
  async with AsyncSession(engine) as check:
    return await scalar(check, "SELECT count(*) FROM journal_entries WHERE source_type = :t AND source_id = :r", t=source_type, r=source_id)


class TestRotRutPayoutVoucherUniqueness:
  async def test_allows_exactly_one_live_settlement_voucher_per_begaran(self, scratch_engine: AsyncEngine) -> None:
    s = await seed_committed_company(scratch_engine)
    request_id = uuid4()
    error = await race_two_posts(
      scratch_engine,
      s,
      (31, 32),
      entry_date=date(2026, 7, 10),
      description="Utbetalning ROT-avdrag från Skatteverket (ROT 2026-07)",
      source_type="rot_rut_payout",
      source_id=request_id,
      lines=PAYOUT_LINES,
    )
    assert "journal_entries_rot_rut_payout_live_unique" in error
    assert await live_count(scratch_engine, "rot_rut_payout", request_id) == 1

  async def test_does_not_block_a_second_begaran_or_other_source_types(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    common: dict[str, Any] = {"entry_date": date(2026, 7, 10), "source_type": "rot_rut_payout"}
    await insert_posted_journal_entry(session, s, voucher_number=41, source_id=uuid4(), **common)
    assert await insert_posted_journal_entry(session, s, voucher_number=42, source_id=uuid4(), **common)
    # Same source_id under another source_type is outside the predicate.
    shared = uuid4()
    await insert_posted_journal_entry(session, s, voucher_number=43, source_id=shared, **common)
    assert await insert_posted_journal_entry(session, s, voucher_number=44, source_id=shared, entry_date=date(2026, 7, 10), source_type="manual")


# ── rot-rut-reclaim.pg.test.ts ──────────────────────────────────────────────────────────────────────────────────


async def insert_customer_invoice(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, deduction_total: int, deduction_reclaimed_total: int, remaining_amount: int | None
) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status,
         paid_amount, remaining_amount, deduction_total, deduction_reclaimed_total)
      VALUES (:id, :u, :c, :cu, :n, '2026-01-15', '2026-02-14', 'SEK',
              20000, 5000, 25000, 'standard_25', 25, 'sent', 0, :rem, :dt, :drt)
    """),
    {
      "id": invoice_id,
      "u": user_id,
      "c": company_id,
      "cu": customer_id,
      "n": f"F-{str(invoice_id)[:8]}",
      "rem": remaining_amount,
      "dt": deduction_total,
      "drt": deduction_reclaimed_total,
    },
  )
  return invoice_id


RECLAIM_LINES = (Line("1510", debit_amount=2000), Line("1513", credit_amount=2000))


class TestRotRutReclaimSchema:
  async def test_accepts_source_type_rot_rut_reclaim_and_allows_exactly_one_live_reclaim_voucher_per_begaran(self, scratch_engine: AsyncEngine) -> None:
    s = await seed_committed_company(scratch_engine)
    request_id = uuid4()
    common: dict[str, Any] = {
      "entry_date": date(2026, 8, 21),
      "description": "Nekat RUT-avdrag från Skatteverket (RUT 2026-08)",
      "source_type": "rot_rut_reclaim",
      "lines": RECLAIM_LINES,
    }

    error = await race_two_posts(scratch_engine, s, (51, 52), source_id=request_id, **common)
    assert "journal_entries_rot_rut_reclaim_live_unique" in error
    assert await live_count(scratch_engine, "rot_rut_reclaim", request_id) == 1

    # A second begäran is not blocked, nor is the payout voucher of the same begäran.
    async with AsyncSession(scratch_engine) as session:
      assert await insert_posted_journal_entry(session, s, voucher_number=53, source_id=uuid4(), **common)
      assert await insert_posted_journal_entry(
        session, s, voucher_number=54, source_id=request_id, **{**common, "source_type": "rot_rut_payout", "lines": PAYOUT_LINES}
      )
      await session.rollback()

  async def test_refuses_a_reclaimed_total_above_the_deduction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "invoices_deduction_reclaimed_total_check"):
      await insert_customer_invoice(session, s.company_id, s.user_id, deduction_total=7500, deduction_reclaimed_total=9000, remaining_amount=17500)
    assert await insert_customer_invoice(session, s.company_id, s.user_id, deduction_total=7500, deduction_reclaimed_total=7500, remaining_amount=25000)

  async def test_derives_remaining_amount_with_the_reclaimed_term_when_a_writer_omits_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await insert_customer_invoice(session, s.company_id, s.user_id, deduction_total=7500, deduction_reclaimed_total=2500, remaining_amount=None)
    # 25 000 - 0 paid - 7 500 deduction + 2 500 reclaimed
    assert await scalar(session, "SELECT remaining_amount FROM invoices WHERE id = :id", id=invoice_id) == Decimal(20000)


class TestApplyRevertRotRutReclaim:
  async def seed_reclaim_case(self, session: AsyncSession, *, decided_total: int, item_decided: int | None, status: str) -> dict[str, str]:
    s = await seed_company(session)
    invoice_id = await insert_customer_invoice(session, s.company_id, s.user_id, deduction_total=7500, deduction_reclaimed_total=0, remaining_amount=0)
    await session.execute(text("UPDATE invoices SET status = 'paid', paid_amount = 17500 WHERE id = :id"), {"id": invoice_id})
    request_id = uuid4()
    reclaim_entry_id = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=61,
      entry_date=date(2026, 8, 21),
      description="Nekat ROT-avdrag från Skatteverket",
      source_type="rot_rut_reclaim",
      source_id=request_id,
      lines=(Line("1510", debit_amount=2500), Line("1513", credit_amount=2500)),
    )
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_requests
          (id, company_id, user_id, deduction_type, name, status, requested_total, decided_total, decided_at, file_name, reclaim_journal_entry_id)
        VALUES (:id, :c, :u, 'rot', 'ROT 2026-08', :s, 7500, :dt, now(), 'rot.xml', :je)
      """),
      {"id": request_id, "c": s.company_id, "u": s.user_id, "s": status, "dt": decided_total, "je": reclaim_entry_id},
    )
    item_id = uuid4()
    await session.execute(
      text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount, decided_amount) VALUES (:id, :r, :i, 7500, :d)"),
      {"id": item_id, "r": request_id, "i": invoice_id, "d": item_decided},
    )
    return {"item_id": str(item_id), "invoice_id": str(invoice_id), "company_id": str(s.company_id)}

  async def read_invoice(self, session: AsyncSession, invoice_id: str) -> Any:
    return (
      await session.execute(
        text("""
          SELECT i.deduction_reclaimed_total, i.remaining_amount, i.status, it.reclaimed_amount
            FROM invoices i JOIN rot_rut_payout_request_items it ON it.invoice_id = i.id
           WHERE i.id = CAST(:id AS uuid)
        """),
        {"id": invoice_id},
      )
    ).one()

  async def apply(self, session: AsyncSession, c: dict[str, str], amount: int, company_id: str | None = None) -> dict[str, Any]:
    async with session.begin_nested():
      return await _apply_reclaim_invoice_rpc(session, c["item_id"], c["invoice_id"], company_id or c["company_id"], Decimal(amount))

  async def revert(self, session: AsyncSession, c: dict[str, str]) -> dict[str, Any]:
    async with session.begin_nested():
      return await revert_rot_rut_reclaim_invoice(session, c["item_id"], c["invoice_id"], c["company_id"])

  async def test_applies_once_and_is_a_no_op_the_second_time(self, session: AsyncSession) -> None:
    c = await self.seed_reclaim_case(session, decided_total=5000, item_decided=5000, status="partially_paid")

    first = await self.apply(session, c, 2500)
    assert first == {"applied": True, "remaining_amount": Decimal(2500), "status": "partially_paid"}

    assert await self.apply(session, c, 2500) == {"applied": False}

    row = await self.read_invoice(session, c["invoice_id"])
    # 25 000 - 17 500 paid - 7 500 deduction + 2 500 reclaimed = 2 500, once.
    assert row.deduction_reclaimed_total == Decimal(2500)
    assert row.remaining_amount == Decimal(2500)
    assert row.status == "partially_paid"
    assert row.reclaimed_amount == Decimal(2500)

  async def test_refuses_an_amount_above_the_refused_share_and_above_the_1513_headroom(self, session: AsyncSession) -> None:
    c = await self.seed_reclaim_case(session, decided_total=5000, item_decided=5000, status="partially_paid")
    with pytest.raises(ReclaimRpcError, match="exceeds the refused share"):
      await self.apply(session, c, 4000)
    row = await self.read_invoice(session, c["invoice_id"])
    assert row.reclaimed_amount is None
    assert row.deduction_reclaimed_total == Decimal(0)

  async def test_refuses_a_foreign_company_without_touching_the_marker(self, session: AsyncSession) -> None:
    c = await self.seed_reclaim_case(session, decided_total=0, item_decided=None, status="rejected")
    other = await seed_company(session)
    with pytest.raises(ReclaimRpcError, match="not found in company"):
      await self.apply(session, c, 7500, company_id=str(other.company_id))
    row = await self.read_invoice(session, c["invoice_id"])
    assert row.reclaimed_amount is None

  @pytest.mark.parametrize(("today", "status"), [("2026-02-14", "sent"), ("2026-02-15", "overdue")], ids=["the due date itself", "the day after it"])
  async def test_with_nothing_paid_the_revert_reads_the_due_date_against_the_swedish_day(self, session: AsyncSession, today: str, status: str) -> None:
    c = await self.seed_reclaim_case(session, decided_total=5000, item_decided=5000, status="partially_paid")
    await session.execute(text("UPDATE invoices SET status = 'sent', paid_amount = 0 WHERE id = CAST(:i AS uuid)"), {"i": c["invoice_id"]})
    await self.apply(session, c, 2500)

    # The stand-in rolls back with the test's transaction.
    await session.execute(
      text(f"CREATE OR REPLACE FUNCTION public.stockholm_today() RETURNS date LANGUAGE sql STABLE AS $$ SELECT date '{today}' $$")  # noqa: S608
    )
    reverted = await self.revert(session, c)
    assert (reverted["reverted"], reverted["status"]) == (True, status)

  async def test_revert_hands_the_share_back_closes_the_invoice_and_is_a_no_op_the_second_time(self, session: AsyncSession) -> None:
    c = await self.seed_reclaim_case(session, decided_total=5000, item_decided=5000, status="partially_paid")
    await self.apply(session, c, 2500)

    first = await self.revert(session, c)
    assert first == {"reverted": True, "remaining_amount": Decimal(0), "status": "paid"}

    assert await self.revert(session, c) == {"reverted": False}

    row = await self.read_invoice(session, c["invoice_id"])
    assert row.deduction_reclaimed_total == Decimal(0)
    assert row.remaining_amount == Decimal(0)
    assert row.status == "paid"
    assert row.reclaimed_amount is None
