"""Port of tests/pg/inventory-counts.pg.test.ts (20261029233000_inventory_counts.sql): the year-end stock count
(inventeringslista, LIV 1955:257).

- a count off balansdagen needs its roll-forward note (CHECK);
- a signed list is frozen: its rows and dates never change, it is never deleted, and it only moves on to booked; a
  booked count never changes (the kept inventory_counts_guard / inventory_count_rows_guard);
- a draft out for BankID signing keeps its rows;
- one booked count per fiscal year;
- a row cannot be hung on another company's count;
- the two pending operation types are allowed.

RLS is dropped (PLAN 4.1 step 4). The company halves of the policies run under tenancy's company_scope; the viewer's
write is refused by the kept enforce_company_writer_role (42501, as RLS did). The last check of 'refuses changes to a
signed list' read a member's DELETE of a signed count as 0 rows because the delete policy hid it; here the guard
raises INVENTORY_COUNT_LOCKED for the member too, and the count stays either way.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import InventoryCount, InventoryCountRow
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_count(session: AsyncSession, company: Seeded, *, count_date: date = date(2026, 12, 31), roll_forward: str | None = None) -> UUID:
  count_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO inventory_counts (id, company_id, user_id, fiscal_period_id, balance_date, count_date, roll_forward_note)
      VALUES (:id, :c, :u, :fp, '2026-12-31', :count_date, :note)
    """),
    {"id": count_id, "c": company.company_id, "u": company.user_id, "fp": company.fiscal_period_id, "count_date": count_date, "note": roll_forward},
  )
  return count_id


async def insert_row(session: AsyncSession, company_id: UUID, count_id: UUID, position: int = 1) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO inventory_count_rows (id, company_id, inventory_count_id, position, description, quantity, unit_cost, value)
      VALUES (:id, :c, :count, :position, 'Kaffe 500 g', 10, 100, 1000)
    """),
    {"id": row_id, "c": company_id, "count": count_id, "position": position},
  )
  return row_id


async def sign(session: AsyncSession, count_id: UUID) -> None:
  await session.execute(
    text("UPDATE inventory_counts SET status = 'signed', signer_name = 'Anna Svensson', signed_at = now() WHERE id = :id"), {"id": count_id}
  )


async def run(session: AsyncSession, sql: str, **params: object) -> None:
  await session.execute(text(sql), params)


class TestSchema:
  async def test_needs_the_roll_forward_note_when_the_stock_was_counted_on_another_day(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session) as missing:
      await insert_count(session, a, count_date=date(2027, 1, 4))
    assert missing.sqlstate == "23514"
    assert await insert_count(session, a, count_date=date(2027, 1, 4), roll_forward="Inleveranser 1-4 jan avräknade")

  async def test_refuses_a_negative_quantity_and_a_write_down_over_100_percent(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    async with refused(session) as negative:
      await run(
        session,
        """INSERT INTO inventory_count_rows (company_id, inventory_count_id, position, description, quantity, unit_cost, value)
           VALUES (:c, :count, 1, 'X', -1, 1, 0)""",
        c=a.company_id,
        count=count_id,
      )
    assert negative.sqlstate == "23514"
    async with refused(session) as write_down:
      await run(
        session,
        """INSERT INTO inventory_count_rows (company_id, inventory_count_id, position, description, quantity, unit_cost, write_down_percent, value)
           VALUES (:c, :count, 1, 'X', 1, 1, 101, 0)""",
        c=a.company_id,
        count=count_id,
      )
    assert write_down.sqlstate == "23514"

  async def test_allows_the_two_pending_operation_types(self, session: AsyncSession) -> None:
    definition = await scalar(
      session,
      """SELECT pg_get_constraintdef(oid) FROM pg_constraint
          WHERE conrelid = 'public.pending_operations'::regclass AND conname = 'pending_operations_operation_type_check'""",
    )
    assert "save_inventory_count" in definition
    assert "book_inventory_count" in definition


class TestTenancy:
  async def test_shows_a_company_only_its_own_counts_and_rows(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    count_id = await insert_count(session, a)
    await insert_row(session, a.company_id, count_id)
    async with company_scope(session, b.user_id, b.company_id):
      seen_by_b = (
        len((await session.execute(select(InventoryCount.id).where(InventoryCount.id == count_id))).all()),
        len((await session.execute(select(InventoryCountRow.id).where(InventoryCountRow.inventory_count_id == count_id))).all()),
      )
    async with company_scope(session, a.user_id, a.company_id):
      seen_by_a = len((await session.execute(select(InventoryCount.id).where(InventoryCount.id == count_id))).all())
    assert seen_by_b == (0, 0)
    assert seen_by_a == 1

  async def test_refuses_a_row_hung_on_another_companys_count(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    count_id = await insert_count(session, a)
    async with as_user(session, b.user_id, b.company_id):
      async with refused(session):
        await run(
          session,
          """INSERT INTO inventory_count_rows (company_id, inventory_count_id, position, description, quantity, unit_cost, value)
             VALUES (:c, :count, 1, 'Smuggel', 1, 1, 1)""",
          c=b.company_id,
          count=count_id,
        )
    assert await scalar(session, "SELECT count(*) FROM inventory_count_rows WHERE inventory_count_id = :id", id=count_id) == 0

  async def test_lets_a_viewer_read_the_counts_but_not_write_them(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    async with company_scope(session, viewer, a.company_id):
      seen = len((await session.execute(select(InventoryCount.id).where(InventoryCount.id == count_id))).all())
    assert seen == 1
    async with as_user(session, viewer, a.company_id):
      async with refused(session) as write:
        await run(session, "UPDATE inventory_counts SET note = 'Ändrad' WHERE id = :id", id=count_id)
    assert write.sqlstate == "42501"

  async def test_another_company_neither_writes_nor_deletes_a_companys_counts(self, session: AsyncSession) -> None:
    # Added in the port: the insert, update and delete policy verbs of both tables, so each policy row names a test.
    a, b = await seed_company(session), await seed_company(session)
    count_id = await insert_count(session, a)
    row_id = await insert_row(session, a.company_id, count_id)
    async with company_scope(session, b.user_id, b.company_id):
      for statement in (
        update(InventoryCount).where(InventoryCount.id == count_id).values(note="Ändrad"),
        update(InventoryCountRow).where(InventoryCountRow.id == row_id).values(quantity=1),
        delete(InventoryCountRow).where(InventoryCountRow.id == row_id),
        delete(InventoryCount).where(InventoryCount.id == count_id),
      ):
        result = await session.execute(statement.execution_options(synchronize_session=False))
        assert result.rowcount == 0  # type: ignore[attr-defined]
    async with as_user(session, b.user_id, b.company_id):
      async with refused(session) as count_write:
        await insert_count(session, Seeded(b.user_id, a.company_id, a.fiscal_period_id))
      async with refused(session) as row_write:
        await insert_row(session, a.company_id, count_id, 2)
    assert (count_write.sqlstate, row_write.sqlstate) == ("42501", "42501")
    assert await scalar(session, "SELECT count(*) FROM inventory_count_rows WHERE inventory_count_id = :id", id=count_id) == 1


class TestSignedListIsFrozen:
  async def test_lets_a_draft_change_and_be_deleted_rows_included(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    row_id = await insert_row(session, a.company_id, count_id)
    await run(session, "UPDATE inventory_count_rows SET quantity = 12, value = 1200 WHERE id = :id", id=row_id)
    async with company_scope(session, a.user_id, a.company_id):
      deleted = await session.execute(delete(InventoryCount).where(InventoryCount.id == count_id).execution_options(synchronize_session=False))
    assert deleted.rowcount == 1  # type: ignore[attr-defined]
    assert await scalar(session, "SELECT count(*) FROM inventory_count_rows WHERE id = :id", id=row_id) == 0

  async def test_keeps_the_rows_of_a_draft_that_is_out_for_bankid_signing(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    row_id = await insert_row(session, a.company_id, count_id)
    # The request signs the archived PDF of the list.
    doc_id = uuid4()
    await run(
      session,
      """INSERT INTO document_attachments (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
         VALUES (:id, :u, :c, 'Inventeringslista.pdf', 'application/pdf', 2048, :path, :sha, 'file_upload')""",
      id=doc_id,
      u=a.user_id,
      c=a.company_id,
      path=f"documents/{a.company_id}/{doc_id}.pdf",
      sha="a" * 64,
    )
    request_id = uuid4()
    await run(
      session,
      """INSERT INTO signing_requests (id, company_id, created_by, created_via, document_id, document_sha256, title, expires_at)
         VALUES (:id, :c, :u, 'app', :doc, :sha, 'Inventeringslista', now() + interval '14 days')""",
      id=request_id,
      c=a.company_id,
      u=a.user_id,
      doc=doc_id,
      sha="a" * 64,
    )
    await run(session, "UPDATE inventory_counts SET signing_request_id = :r WHERE id = :id", r=request_id, id=count_id)
    async with refused(session, "INVENTORY_COUNT_LOCKED"):
      await run(session, "UPDATE inventory_count_rows SET quantity = 1 WHERE id = :id", id=row_id)

  async def test_never_jumps_from_draft_to_booked(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    async with refused(session, "INVENTORY_COUNT_NOT_SIGNED"):
      await run(session, "UPDATE inventory_counts SET status = 'booked', signer_name = 'A', signed_at = now(), booked_at = now() WHERE id = :id", id=count_id)

  async def test_refuses_changes_to_a_signed_list_its_rows_and_its_deletion(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    count_id = await insert_count(session, a)
    row_id = await insert_row(session, a.company_id, count_id)
    await sign(session, count_id)
    for sql in ("UPDATE inventory_count_rows SET quantity = 1 WHERE id = :id", "DELETE FROM inventory_count_rows WHERE id = :id"):
      async with refused(session, "INVENTORY_COUNT_LOCKED"):
        await run(session, sql, id=row_id)
    async with refused(session, "INVENTORY_COUNT_LOCKED"):
      await insert_row(session, a.company_id, count_id, 2)
    for sql in (
      "UPDATE inventory_counts SET count_date = '2026-12-30', roll_forward_note = 'x' WHERE id = :id",
      "UPDATE inventory_counts SET status = 'draft' WHERE id = :id",
      "DELETE FROM inventory_counts WHERE id = :id",
    ):
      async with refused(session, "INVENTORY_COUNT_LOCKED"):
        await run(session, sql, id=count_id)
    async with company_scope(session, a.user_id, a.company_id):
      async with refused(session, "INVENTORY_COUNT_LOCKED"):
        await session.execute(delete(InventoryCount).where(InventoryCount.id == count_id).execution_options(synchronize_session=False))
    assert await scalar(session, "SELECT count(*) FROM inventory_counts WHERE id = :id", id=count_id) == 1

  async def test_books_a_signed_count_once_per_fiscal_year_and_never_changes_it_after(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    first = await insert_count(session, a)
    await insert_row(session, a.company_id, first)
    await sign(session, first)
    entry_id = await insert_posted_journal_entry(session, a, voucher_number=1)
    await run(session, "UPDATE inventory_counts SET status = 'booked', journal_entry_id = :e, booked_at = now() WHERE id = :id", e=entry_id, id=first)
    for sql in ("UPDATE inventory_counts SET note = 'efteråt' WHERE id = :id", "UPDATE inventory_counts SET journal_entry_id = NULL WHERE id = :id"):
      async with refused(session, "INVENTORY_COUNT_LOCKED"):
        await run(session, sql, id=first)

    second = await insert_count(session, a)
    await sign(session, second)
    async with refused(session) as twice:
      await run(session, "UPDATE inventory_counts SET status = 'booked', booked_at = now() WHERE id = :id", id=second)
    assert twice.sqlstate == "23505"
