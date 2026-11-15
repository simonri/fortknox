"""Port of src/lib/core/bookkeeping/__tests__/correction-junction-relink.pg.test.ts (#2364).

correctEntry (storno-service.ts relinkTransactionsToEntry) re-points both anchors of a bank row from the reversed
original to the posted correction: transactions.journal_entry_id and the transaction_voucher_links junction. The two
UPDATEs it issues run here as the correcting user: the junction move must not be blocked by
aa_enforce_company_writer_role or the immutability triggers, and role and allocated_amount survive the move.

- run: the three relink shapes, as raw SQL under as_user (app.user_id), as Accounted ran them under withUserContext.
- needs_stub: the tenant case. Accounted's RLS made a member of another company move nothing even when naming the
  victim's company_id; Fortknox's equivalent is tenancy's CompanyScoped hook (PLAN 4.2), so the case runs the same two
  UPDATEs as ORM statements inside api.companies.scoping.company_scope.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.banking import Transaction, TransactionVoucherLink
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_transaction,
  insert_user,
  post,
  scalar,
  seed_company,
)
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POINTER_RELINK = "UPDATE transactions SET journal_entry_id = :to WHERE company_id = :c AND journal_entry_id = :from"
JUNCTION_RELINK = "UPDATE transaction_voucher_links SET journal_entry_id = :to WHERE company_id = :c AND journal_entry_id = :from"


async def _insert_link(session: AsyncSession, seeded: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: int, role: str = "bank_line") -> UUID:
  link_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, :je, :amount, :role)
    """),
    {"id": link_id, "u": seeded.user_id, "c": seeded.company_id, "t": transaction_id, "je": journal_entry_id, "amount": Decimal(amount), "role": role},
  )
  return link_id


async def _insert_entry_at_status(
  session: AsyncSession, seeded: Seeded, voucher_number: int, *, reversed_: bool = False, correction_of_id: UUID | None = None
) -> UUID:
  entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=voucher_number)
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
      VALUES (:je, '4000', 1000, 0), (:je, '1930', 0, 1000)
    """),
    {"je": entry_id},
  )
  if correction_of_id:
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :o WHERE id = :id"), {"o": correction_of_id, "id": entry_id})
  await post(session, entry_id)
  if reversed_:
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def _seed_correction_pair(session: AsyncSession, seeded: Seeded) -> tuple[UUID, UUID]:
  """A reversed original and its posted correction: correctEntry()'s end state before the relink."""
  original = await _insert_entry_at_status(session, seeded, 1, reversed_=True)
  correction = await _insert_entry_at_status(session, seeded, 2, correction_of_id=original)
  return original, correction


async def _links_of(session: AsyncSession, transaction_id: UUID) -> list[dict[str, Any]]:
  rows = (
    await session.execute(
      text("""
        SELECT journal_entry_id, role, allocated_amount::text AS allocated_amount
          FROM transaction_voucher_links WHERE transaction_id = :t ORDER BY journal_entry_id
      """),
      {"t": transaction_id},
    )
  ).mappings()
  return [dict(row) for row in rows]


async def _is_booked(session: AsyncSession, transaction_id: UUID) -> bool:
  return await scalar(session, "SELECT public.is_transaction_booked(:t)", t=transaction_id)


async def _relink(session: AsyncSession, company_id: UUID, from_id: UUID, to_id: UUID) -> tuple[int, int]:
  params = {"c": company_id, "from": from_id, "to": to_id}
  pointer = await session.execute(text(POINTER_RELINK), params)
  junction = await session.execute(text(JUNCTION_RELINK), params)
  return pointer.rowcount, junction.rowcount  # type: ignore[attr-defined]


async def test_bulk_book_n1_shape_pointer_and_bank_line_link_both_move(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  original, correction = await _seed_correction_pair(session, seeded)
  tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-1000, journal_entry_id=original)
  await _insert_link(session, seeded, tx, original, -1000)

  async with as_user(session, seeded.user_id, seeded.company_id):
    assert await _relink(session, seeded.company_id, original, correction) == (1, 1)
    assert await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=tx) == correction
    assert await _links_of(session, tx) == [{"journal_entry_id": correction, "role": "bank_line", "allocated_amount": "-1000.00"}]
    assert await _is_booked(session, tx) is True
    # Nothing is left anchored to the reversed original.
    assert await scalar(session, "SELECT count(*) FROM transaction_voucher_links WHERE journal_entry_id = :je", je=original) == 0


async def test_samlingsverifikat_the_junction_is_the_only_anchor_and_follows_the_correction(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  original, correction = await _seed_correction_pair(session, seeded)
  tx_a = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-600)
  tx_b = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-400)
  for tx, amount in ((tx_a, -600), (tx_b, -400)):
    await _insert_link(session, seeded, tx, original, amount)

  async with as_user(session, seeded.user_id, seeded.company_id):
    assert await _relink(session, seeded.company_id, original, correction) == (0, 2)
    assert await _links_of(session, tx_a) == [{"journal_entry_id": correction, "role": "bank_line", "allocated_amount": "-600.00"}]
    assert await _links_of(session, tx_b) == [{"journal_entry_id": correction, "role": "bank_line", "allocated_amount": "-400.00"}]
    # Both still read as booked: deleting the links would have pushed them back into Att bokföra.
    assert await _is_booked(session, tx_a) is True
    assert await _is_booked(session, tx_b) is True


async def test_1_n_split_and_residual_shapes_only_the_slice_on_the_corrected_entry_moves(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  original, correction = await _seed_correction_pair(session, seeded)
  other = await _insert_entry_at_status(session, seeded, 3)
  tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-1010)
  await _insert_link(session, seeded, tx, original, -1000)
  await _insert_link(session, seeded, tx, other, -10, role="other")

  async with as_user(session, seeded.user_id, seeded.company_id):
    assert await _relink(session, seeded.company_id, original, correction) == (0, 1)
    rows = await _links_of(session, tx)
    assert len(rows) == 2
    assert {"journal_entry_id": correction, "role": "bank_line", "allocated_amount": "-1000.00"} in rows
    assert {"journal_entry_id": other, "role": "other", "allocated_amount": "-10.00"} in rows


@pytest.mark.needs_stub("api.companies.scoping.company_scope")
async def test_is_tenant_scoped_a_member_of_another_company_moves_nothing(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  original, correction = await _seed_correction_pair(session, seeded)
  tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-1000, journal_entry_id=original)
  await _insert_link(session, seeded, tx, original, -1000)
  outsider = await insert_user(session)
  other_company = await insert_company(session, outsider)
  await insert_company_member(session, other_company, outsider, "owner")

  async with company_scope(session, outsider, other_company):
    pointer = await session.execute(
      update(Transaction)
      .where(Transaction.company_id == seeded.company_id, Transaction.journal_entry_id == original)
      .values(journal_entry_id=correction)
      .execution_options(synchronize_session=False)
    )
    junction = await session.execute(
      update(TransactionVoucherLink)
      .where(TransactionVoucherLink.company_id == seeded.company_id, TransactionVoucherLink.journal_entry_id == original)
      .values(journal_entry_id=correction)
      .execution_options(synchronize_session=False)
    )
    assert (pointer.rowcount, junction.rowcount) == (0, 0)  # type: ignore[attr-defined]
  async with as_user(session, seeded.user_id, seeded.company_id):
    assert await _links_of(session, tx) == [{"journal_entry_id": original, "role": "bank_line", "allocated_amount": "-1000.00"}]
