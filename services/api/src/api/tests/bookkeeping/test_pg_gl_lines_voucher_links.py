"""Port of tests/pg/gl-lines-voucher-links.pg.test.ts (migration 20260824190000_gl_lines_consider_voucher_links): a
verifikat anchored to a transaction only through transaction_voucher_links (bulk-book samlingsverifikat, residual
bookings) counts as matched in both GL RPCs exactly like a pointer-linked one.

get_unlinked_gl_lines is ported (api.common.gl_lines) and is_transaction_booked is kept in SQL, so those halves of
each case run. get_account_gl_lines_for_matching is reconciliation's (a PortStub until reconciliation lands): each
case's candidate and linked_transaction_count assertions are a needs_stub twin with the same scenario."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.gl_lines import get_unlinked_gl_lines
from api.reconciliation.service import get_account_gl_lines_for_matching
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_matching = pytest.mark.needs_stub("api.reconciliation.service.get_account_gl_lines_for_matching")


async def link_through_junction(session: AsyncSession, s: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: int, role: str = "other") -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, :je, :a, :role)
    """),
    {"id": uuid4(), "u": s.user_id, "c": s.company_id, "t": transaction_id, "je": journal_entry_id, "a": amount, "role": role},
  )


async def unlinked_ids(session: AsyncSession, s: Seeded) -> list[UUID]:
  return [row.journal_entry_id for row in await get_unlinked_gl_lines(session, s.company_id, "1930", None, None)]


async def candidates(session: AsyncSession, s: Seeded, *, include_matched: bool) -> list[dict[str, Any]]:
  return await get_account_gl_lines_for_matching(session, s.company_id, "1930", None, None, include_matched=include_matched)


def count_for(rows: list[dict[str, Any]], entry_id: UUID) -> int | None:
  return next((int(r["linked_transaction_count"]) for r in rows if str(r["journal_entry_id"]) == str(entry_id)), None)


def ids_of(rows: list[dict[str, Any]]) -> list[str]:
  return [str(r["journal_entry_id"]) for r in rows]


# ── Scenarios ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def junction_only(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  # Control: an unlinked verifikat on 1930 keeps surfacing.
  unlinked_entry = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 6, 10),
    description="Utan koppling",
    lines=(Line("6570", debit_amount=45), Line("1930", credit_amount=45)),
  )
  # Junction-linked: the transaction's pointer stays NULL.
  junction_entry = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=2,
    entry_date=date(2026, 6, 11),
    description="Bankavgift: restbelopp",
    lines=(Line("6570", debit_amount=10), Line("1930", credit_amount=10)),
  )
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=-10, transaction_date=date(2026, 6, 11), cash_account_id=cash_account_id)
  await link_through_junction(session, s, tx_id, junction_entry, -10)
  return s, unlinked_entry, junction_entry


async def pointer_and_junction(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  entry = await insert_posted_journal_entry(
    session, s, voucher_number=1, entry_date=date(2026, 6, 12), lines=(Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))
  )
  tx_id = await insert_transaction(
    session, s.company_id, s.user_id, amount=1000, transaction_date=date(2026, 6, 12), cash_account_id=cash_account_id, journal_entry_id=entry
  )
  await link_through_junction(session, s, tx_id, entry, 1000)
  return s, entry


async def one_to_n(session: AsyncSession) -> tuple[Seeded, UUID, UUID, UUID, UUID]:
  # A lump payout of -800 settles two utlägg verifikat booked per receipt (-500 and -300 on 1930).
  # linkTransactionToVouchers leaves the pointer NULL and writes one bank_line slice per verifikat.
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  control = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 6, 9),
    description="Utan koppling",
    lines=(Line("6570", debit_amount=45), Line("1930", credit_amount=45)),
  )
  utlagg1 = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=2,
    entry_date=date(2026, 6, 10),
    description="Utlägg kvitto 1",
    lines=(Line("5410", debit_amount=500), Line("1930", credit_amount=500)),
  )
  utlagg2 = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=3,
    entry_date=date(2026, 6, 10),
    description="Utlägg kvitto 2",
    lines=(Line("6110", debit_amount=300), Line("1930", credit_amount=300)),
  )
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=-800, transaction_date=date(2026, 6, 11), cash_account_id=cash_account_id)
  await link_through_junction(session, s, tx_id, utlagg1, -500, "bank_line")
  await link_through_junction(session, s, tx_id, utlagg2, -300, "bank_line")
  return s, control, utlagg1, utlagg2, tx_id


class TestGlLineRpcsTreatTransactionVoucherLinksAsLinks:
  async def test_hides_a_junction_linked_verifikat_from_the_unlinked_list_and_the_default_candidates(self, session: AsyncSession) -> None:
    s, unlinked_entry, junction_entry = await junction_only(session)
    ids = await unlinked_ids(session, s)
    assert unlinked_entry in ids
    assert junction_entry not in ids

  @needs_matching
  async def test_hides_a_junction_linked_verifikat_from_the_default_candidates_matching_half(self, session: AsyncSession) -> None:
    s, unlinked_entry, junction_entry = await junction_only(session)
    default = ids_of(await candidates(session, s, include_matched=False))
    assert str(unlinked_entry) in default
    assert str(junction_entry) not in default
    with_matched = await candidates(session, s, include_matched=True)
    assert count_for(with_matched, junction_entry) == 1
    assert count_for(with_matched, unlinked_entry) == 0

  async def test_does_not_double_count_a_transaction_that_is_both_pointer_and_junction_linked_to_the_same_verifikat(self, session: AsyncSession) -> None:
    s, entry = await pointer_and_junction(session)
    # The pointer-based reader sees it linked once, as the matching RPC must.
    assert entry not in await unlinked_ids(session, s)

  @needs_matching
  async def test_does_not_double_count_a_pointer_and_junction_linked_transaction_matching_half(self, session: AsyncSession) -> None:
    s, entry = await pointer_and_junction(session)
    assert count_for(await candidates(session, s, include_matched=True), entry) == 1

  async def test_treats_one_transaction_split_over_two_verifikat_as_a_link_on_each(self, session: AsyncSession) -> None:
    s, control, utlagg1, utlagg2, tx_id = await one_to_n(session)
    ids = await unlinked_ids(session, s)
    assert control in ids
    assert utlagg1 not in ids
    assert utlagg2 not in ids

    # The slices explain the whole row, and the canonical predicate agrees.
    total = (
      await session.execute(text("SELECT sum(allocated_amount) FROM transaction_voucher_links WHERE transaction_id = :t AND role = 'bank_line'"), {"t": tx_id})
    ).scalar_one()
    assert Decimal(total) == -800
    booked = (await session.execute(text("SELECT public.is_transaction_booked(:t)"), {"t": tx_id})).scalar_one()
    assert booked is True

  @needs_matching
  async def test_treats_one_transaction_split_over_two_verifikat_as_a_link_on_each_matching_half(self, session: AsyncSession) -> None:
    s, control, utlagg1, utlagg2, _ = await one_to_n(session)
    default = ids_of(await candidates(session, s, include_matched=False))
    assert str(control) in default
    assert str(utlagg1) not in default
    assert str(utlagg2) not in default
    with_matched = await candidates(session, s, include_matched=True)
    assert count_for(with_matched, utlagg1) == 1
    assert count_for(with_matched, utlagg2) == 1
    assert count_for(with_matched, control) == 0
