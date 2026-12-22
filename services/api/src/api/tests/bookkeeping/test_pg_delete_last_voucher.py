"""Port of src/lib/bookkeeping/__tests__/delete-last-voucher.pg.test.ts (9 cases): the delete_last_voucher RPC (ported
as api.bookkeeping.journal_rpc.delete_last_voucher, reached through the engine) and the immutability triggers it has to
get past, against the real database. `as_user` is Accounted's withUserContext."""

import json
from datetime import date
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_document,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_journal_entry,
  refused,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def gone(session: AsyncSession, entry_id: UUID) -> bool:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one() == 0


async def delete(session: AsyncSession, s: Seeded, entry_id: UUID) -> dict[str, object]:
  async with as_user(session, s.user_id, s.company_id):
    return await engine.delete_last_voucher(session, s.company_id, str(entry_id))


async def test_deletes_the_last_posted_voucher_in_a_series(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  await delete(session, s, entry_id)
  assert await gone(session, entry_id)


async def test_flips_original_from_reversed_back_to_posted_when_its_storno_is_deleted(session: AsyncSession) -> None:
  s = await seed_company(session)
  original = await insert_posted_journal_entry(session, s, voucher_number=1)
  storno = await insert_posted_journal_entry(session, s, voucher_number=2, source_type="storno", reverses_id=original)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  await delete(session, s, storno)
  status, reversed_by = (await session.execute(text("SELECT status, reversed_by_id FROM journal_entries WHERE id = :id"), {"id": original})).one()
  assert status == "posted"
  assert reversed_by is None


async def test_blocks_direct_delete_on_a_posted_entry_without_the_bypass_flag(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  async with refused(session, "(?i)Cannot delete journal entries"):
    await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})


async def test_blocks_update_of_arbitrary_fields_on_a_posted_entry_even_when_bypass_flag_is_set(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  async with refused(session, "(?i)Cannot modify a posted journal entry"):
    await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
    await session.execute(text("UPDATE journal_entries SET description = 'tampered' WHERE id = :id"), {"id": entry_id})


async def test_clears_journal_entry_id_on_attached_documents_and_deletes_the_voucher(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  doc = await insert_document(session, s, entry_id)
  await delete(session, s, entry_id)
  assert await gone(session, entry_id)
  assert (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = :id"), {"id": doc})).scalar_one() is None


async def test_blocks_reversed_to_posted_update_without_the_bypass_flag(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
  async with refused(session, "(?i)Cannot modify a reversed journal entry"):
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})


async def test_blocks_direct_update_that_nulls_journal_entry_id_without_the_bypass_flag(session: AsyncSession) -> None:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  doc = await insert_document(session, s, entry_id)
  async with refused(session, "BFL_DOCUMENT_IMMUTABILITY"):
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE id = :id"), {"id": doc})


async def test_deletes_a_draft_entry_without_touching_the_voucher_series(session: AsyncSession) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, draft)
  result = await delete(session, s, draft)
  assert result["deleted"] is True
  assert result["was_draft"] is True
  assert await gone(session, draft)


async def test_deletes_a_draft_even_when_the_fiscal_period_is_locked(session: AsyncSession) -> None:
  s = await seed_company(session)
  draft = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, draft)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
  await delete(session, s, draft)
  assert await gone(session, draft)


async def test_refuses_a_caller_who_is_not_owner_or_admin(session: AsyncSession) -> None:
  """Extra: the RPC's role gate (company owner/admin) as the port raises it."""
  from api.bookkeeping.journal_rpc import RpcError

  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 6, 1))
  await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c"), {"c": s.company_id})
  with pytest.raises(RpcError, match="Only company owners and admins can delete vouchers"):
    await delete(session, s, entry_id)
  assert not await gone(session, entry_id)


async def book_bank_row(session: AsyncSession, s: Seeded, bank_row: UUID, series: str) -> UUID:
  entry_id = await insert_draft_journal_entry(session, s, voucher_number=1, voucher_series=series, source_type="bank_transaction", source_id=bank_row)
  await insert_lines(session, entry_id, [Line("6540", debit_amount=1000), Line("1930", credit_amount=1000)])
  context = [{"transaction_id": str(bank_row), "cash_account_id": None, "settlement_account": "1930", "date": "2026-06-01", "amount": -1000, "currency": "SEK"}]
  await session.execute(
    text("UPDATE journal_entries SET bank_booking_context = CAST(:ctx AS jsonb), status = 'posted' WHERE id = :o"), {"ctx": json.dumps(context), "o": entry_id}
  )
  return entry_id


async def stornoed_bank_booking(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID, UUID]:
  """A bank row whose verifikat was un-booked with a storno: (bank row, original, storno)."""
  bank_row = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, category)
      VALUES (:id, :c, :u, 'SEK', -1000, '2026-06-01', 'KORTKÖP', 'uncategorized')
    """),
    {"id": bank_row, "c": s.company_id, "u": s.user_id},
  )
  original = await book_bank_row(session, s, bank_row, "A")
  storno = await insert_posted_journal_entry(session, s, voucher_number=2, source_type="storno", reverses_id=original)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  return bank_row, original, storno


async def test_deleting_a_storno_books_the_bank_row_of_its_original_again(session: AsyncSession) -> None:
  s = await seed_company(session)
  bank_row, original, storno = await stornoed_bank_booking(session, s)
  await delete(session, s, storno)
  audited = text("SELECT old_state #>> '{register_effects,reanchored_transaction_id}' FROM audit_log WHERE record_id = :e AND old_state ? 'register_effects'")
  assert (await session.execute(audited, {"e": storno})).scalar_one() == str(bank_row)
  row = (await session.execute(text("SELECT journal_entry_id, is_business FROM transactions WHERE id = :id"), {"id": bank_row})).one()
  assert tuple(row) == (original, True)


async def test_leaves_an_ignored_bank_row_alone(session: AsyncSession) -> None:
  s = await seed_company(session)
  bank_row, _, storno = await stornoed_bank_booking(session, s)
  await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :id"), {"id": bank_row})
  await delete(session, s, storno)
  assert (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": bank_row})).scalar_one() is None


async def test_refuses_to_delete_a_storno_whose_bank_row_is_booked_again(session: AsyncSession) -> None:
  s = await seed_company(session)
  bank_row, original, storno = await stornoed_bank_booking(session, s)
  again = await book_bank_row(session, s, bank_row, "B")
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :id"), {"e": again, "id": bank_row})
  with pytest.raises(Exception, match="bokförd igen"):
    await delete(session, s, storno)
  assert not await gone(session, storno)
  assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": original})).scalar_one() == "reversed"


async def test_a_rattelse_refuses_an_original_its_storno_already_reverses(session: AsyncSession) -> None:
  """A storno moved out of a locked year leaves its original 'posted' (correct_entry_metadata, correct_entry_lines_inline)."""
  s = await seed_company(session)
  original = await insert_posted_journal_entry(session, s, voucher_number=1)
  await insert_posted_journal_entry(session, s, voucher_number=2, source_type="storno", reverses_id=original)
  line = (await session.execute(text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1"), {"e": original})).scalar_one()
  with pytest.raises(Exception, match="redan rättad med storno"):
    await engine.correct_entry_metadata(session, s.company_id, str(original), None, "2026-06-02", s.user_id)
  with pytest.raises(Exception, match="redan rättad med storno"):
    await engine.correct_entry_lines_inline(session, s.company_id, str(original), [line], [], s.user_id)
