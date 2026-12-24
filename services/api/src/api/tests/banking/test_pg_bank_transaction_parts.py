"""Port of tests/pg/bank-transaction-parts.pg.test.ts (7 cases): the Bankgirot split of a bank row (migration
20261013200000).

Accounted's row level security becomes the company scope (PLAN 4.2): the reads and writes are ORM statements in a member's
scope. A viewer's write was refused by the write policy; here with_route_context(require_write) refuses it before any
statement runs (integrity/test_pg_rls_role_gate.py), so the viewer half asserts the read. The service role is the sync's
session without a scope, through the one writer, store_transaction_parts. The `anon` half has no counterpart (PLAN 4.1
step 4: no anonymous database caller)."""

from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.banking import BankTransactionPart
from api.tests.banking.pg_world import scalar
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_transaction, insert_user, refused, seed_company
from api.transactions.parts_store import store_transaction_parts
from sqlalchemy import CursorResult, delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 10, 12)


async def seed_part(session: AsyncSession, company_id: UUID, transaction_id: UUID, seq: int, amount: int = 500, **columns: Any) -> UUID:
  values = {
    "company_id": company_id,
    "transaction_id": transaction_id,
    "seq": seq,
    "amount": amount,
    "currency": "SEK",
    "counterparty_name": "Kund AB",
    "reference": "1001000000017",
    "invoice_numbers": ["1001"],
    **columns,
  }
  names = ", ".join(values)
  return await scalar(session, f"INSERT INTO bank_transaction_parts ({names}) VALUES ({', '.join(f':{n}' for n in values)}) RETURNING id", **values)


async def seed_split_row(session: AsyncSession) -> tuple[Seeded, UUID]:
  company = await seed_company(session)
  tx = await insert_transaction(session, company.company_id, company.user_id, amount=1500, transaction_date=DAY, description="Bg-inbetalning")
  await seed_part(session, company.company_id, tx, 1, 500)
  await seed_part(session, company.company_id, tx, 2, 1000)
  return company, tx


async def count_parts(session: AsyncSession, transaction_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM bank_transaction_parts WHERE transaction_id = :t", t=transaction_id)


async def visible_parts(session: AsyncSession, transaction_id: UUID) -> int:
  """What an ORM read sees in the caller's scope."""
  return (await session.execute(select(func.count(BankTransactionPart.id)).where(BankTransactionPart.transaction_id == transaction_id))).scalar_one()


async def delete_parts(session: AsyncSession, transaction_id: UUID) -> int:
  statement = delete(BankTransactionPart).where(BankTransactionPart.transaction_id == transaction_id).execution_options(synchronize_session=False)
  return cast(CursorResult[Any], await session.execute(statement)).rowcount


class TestWhoReadsAndWritesTheSplit:
  async def test_lets_a_member_of_the_company_read_its_parts_and_hides_them_from_another_company(self, session: AsyncSession) -> None:
    company, tx = await seed_split_row(session)
    async with company_scope(session, company.user_id, company.company_id):
      parts = (await session.execute(select(BankTransactionPart).where(BankTransactionPart.transaction_id == tx).order_by(BankTransactionPart.seq))).scalars()
      assert [(p.seq, p.amount, p.counterparty_name, p.invoice_numbers) for p in parts] == [(1, 500, "Kund AB", ["1001"]), (2, 1000, "Kund AB", ["1001"])]
    session.expunge_all()

    other = await seed_company(session)
    async with company_scope(session, other.user_id, other.company_id):
      assert await visible_parts(session, tx) == 0
      by_company = select(func.count(BankTransactionPart.id)).where(BankTransactionPart.company_id == company.company_id)
      assert (await session.execute(by_company)).scalar_one() == 0

  async def test_lets_a_member_replace_and_delete_parts_a_viewer_reads_them_and_another_company_never_writes_them(self, session: AsyncSession) -> None:
    company, tx = await seed_split_row(session)
    async with company_scope(session, company.user_id, company.company_id):
      assert await delete_parts(session, tx) == 2
      session.add(BankTransactionPart(company_id=company.company_id, transaction_id=tx, seq=1, amount=1500, currency="SEK"))
      await session.flush()
      assert await visible_parts(session, tx) == 1
    session.expunge_all()

    viewer = await insert_user(session)
    await insert_company_member(session, company.company_id, viewer, "viewer")
    async with company_scope(session, viewer, company.company_id):
      assert await visible_parts(session, tx) == 1

    other = await seed_company(session)
    async with company_scope(session, other.user_id, other.company_id):
      assert await delete_parts(session, tx) == 0
      session.add(BankTransactionPart(company_id=company.company_id, transaction_id=tx, seq=3, amount=1, currency="SEK"))
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge_all()
    assert await count_parts(session, tx) == 1

  async def test_gives_the_cron_sync_the_writes_it_needs(self, session: AsyncSession) -> None:
    company, tx = await seed_split_row(session)
    await store_transaction_parts(session, company.company_id, tx, [{"amount": 1500, "currency": "SEK"}])
    stored = (await session.execute(text("SELECT seq, amount FROM bank_transaction_parts WHERE transaction_id = :t"), {"t": tx})).all()
    assert [tuple(row) for row in stored] == [(1, 1500)]


class TestTheShapeTheTableEnforces:
  async def test_deletes_the_parts_with_their_transaction(self, session: AsyncSession) -> None:
    _, tx = await seed_split_row(session)
    assert await count_parts(session, tx) == 2
    await session.execute(text("DELETE FROM transactions WHERE id = :t"), {"t": tx})
    assert await count_parts(session, tx) == 0

  async def test_refuses_two_parts_at_the_same_position_of_one_transaction_and_takes_the_same_position_on_another(self, session: AsyncSession) -> None:
    company, tx = await seed_split_row(session)
    async with refused(session) as refusal:
      await seed_part(session, company.company_id, tx, 2)
    assert refusal.constraint == "bank_transaction_parts_transaction_id_seq_key"
    other = await insert_transaction(session, company.company_id, company.user_id, amount=700, transaction_date=DAY)
    assert await seed_part(session, company.company_id, other, 2, 700)

  @pytest.mark.parametrize(
    ("seq", "columns"),
    [
      pytest.param(0, {}, id="a position below 1"),
      pytest.param(3, {"suggestion_reason": "guess"}, id="an unknown reason"),
      pytest.param(3, {"suggested_invoice_id": uuid4(), "suggested_supplier_invoice_id": uuid4()}, id="both kinds of invoice"),
    ],
  )
  async def test_refuses_a_position_below_1_an_unknown_reason_and_a_part_suggesting_both_kinds_of_invoice(
    self, session: AsyncSession, seq: int, columns: dict[str, Any]
  ) -> None:
    company, tx = await seed_split_row(session)
    async with refused(session) as refusal:
      await seed_part(session, company.company_id, tx, seq, **columns)
    assert refusal.sqlstate == "23514"

  async def test_stamps_updated_at_on_an_update_and_drops_a_suggestion_whose_invoice_is_deleted(self, session: AsyncSession) -> None:
    company, tx = await seed_split_row(session)
    # now() is the transaction's, so the part's last update is moved back to see the trigger's stamp.
    part = await seed_part(session, company.company_id, tx, 3, updated_at=date(2026, 1, 1))
    owner = {"c": company.company_id, "u": company.user_id}
    customer = await scalar(
      session, "INSERT INTO customers (company_id, user_id, name, customer_type) VALUES (:c, :u, 'Kund AB', 'swedish_business') RETURNING id", **owner
    )
    invoice = await scalar(
      session,
      """INSERT INTO invoices (company_id, user_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
                               vat_treatment, paid_amount, remaining_amount)
         VALUES (:c, :u, :k, '1001', '2026-09-12', '2026-10-12', 'sent', 'SEK', 400, 100, 500, 'standard_25', 0, 500) RETURNING id""",
      **owner,
      k=customer,
    )
    await session.execute(
      text("UPDATE bank_transaction_parts SET suggested_invoice_id = :i, suggestion_reason = 'ocr_exact' WHERE id = :p"), {"i": invoice, "p": part}
    )
    suggested = "SELECT suggested_invoice_id FROM bank_transaction_parts WHERE id = :p"
    assert await scalar(session, suggested, p=part) == invoice
    assert await scalar(session, "SELECT updated_at = now() FROM bank_transaction_parts WHERE id = :p", p=part) is True

    await session.execute(text("DELETE FROM invoices WHERE id = :i"), {"i": invoice})
    assert await scalar(session, suggested, p=part) is None
    assert await count_parts(session, tx) == 3
