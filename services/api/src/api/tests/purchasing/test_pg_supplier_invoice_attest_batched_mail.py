"""Port of tests/pg/supplier-invoice-attest-batched-mail.pg.test.ts (crm#1569, migration
20261102114000_supplier_invoice_attest_batched_mail): the batched attest mail's tables, the link credentials
(supplier_invoice_attest_batches) and the jobs' send log (supplier_invoice_attest_mail_state).

The TS's "permission denied" for a session and for anon are grants of Supabase roles, which the database no longer has
(PLAN 4.1 step 4). In their place the rows are read inside a company's scope, and another company's scope sees none.
"""

from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.purchasing import SupplierInvoiceAttestBatch, SupplierInvoiceAttestMailState
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def new_hash() -> str:
  return sha256(str(uuid4()).encode()).hexdigest()


async def seed_invoice(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  supplier_id, invoice_id = uuid4(), uuid4()
  owner = {"u": user_id, "c": company_id, "s": supplier_id}
  await session.execute(text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:s, :u, :c, 'Möbelfirman AB')"), owner)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, subtotal, vat_amount, total)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, '2026-10-01', '2026-10-31', 8000, 2000, 10000)
    """),
    {"id": invoice_id, **owner, "number": f"F-{str(invoice_id)[:8]}"},
  )
  return invoice_id


async def count_in_scope(
  session: AsyncSession, model: type[SupplierInvoiceAttestBatch] | type[SupplierInvoiceAttestMailState], user_id: UUID, company_id: UUID
) -> int:
  async with company_scope(session, user_id, company_id):
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


class TestSupplierInvoiceAttestBatches:
  async def test_defaults_to_7_days_and_takes_only_a_hash_a_known_kind_and_1_to_200_invoices(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await seed_invoice(session, s.company_id, s.user_id)
    second = await seed_invoice(session, s.company_id, s.user_id)

    async def insert(kind: str, invoice_ids: list[UUID], token_hash: str | None = None) -> UUID:
      return (
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_attest_batches (company_id, attester_user_id, kind, invoice_ids, token_hash)
            VALUES (:c, :u, :kind, CAST(:ids AS uuid[]), :hash) RETURNING id
          """),
          {"c": s.company_id, "u": s.user_id, "kind": kind, "ids": invoice_ids, "hash": token_hash or new_hash()},
        )
      ).scalar_one()

    batch_id = await insert("request", [first, second])
    await insert("reminder", [first])

    row = (
      await session.execute(
        text("""
          SELECT extract(epoch FROM (expires_at - created_at)) / 86400 AS days, send_attempts, send_lease_until = '-infinity' AS free
            FROM supplier_invoice_attest_batches WHERE id = :id
        """),
        {"id": batch_id},
      )
    ).one()
    # No run holds it: '-infinity', so "free" is one comparison, never a null check.
    assert (round(row.days), row.send_attempts, row.free) == (7, 1, True)
    async with refused(session, "null value"):
      await session.execute(text("UPDATE supplier_invoice_attest_batches SET send_lease_until = NULL WHERE id = :id"), {"id": batch_id})

    async def retry(attempts: int) -> int:
      """A retry takes the row in one conditional update: a fresh token and a lease, only while it is unsent, unretired,
      free (no live lease) and still at the try this run read. A second run reading the same try gets nothing."""
      taken = await session.execute(
        text("""
          UPDATE supplier_invoice_attest_batches
             SET token_hash = :hash, send_attempts = :attempts + 1, send_lease_until = now() + interval '15 minutes'
           WHERE id = :id AND send_attempts = :attempts AND mail_sent_at IS NULL AND consumed_at IS NULL AND send_lease_until < now()
          RETURNING id
        """),
        {"id": unsent, "attempts": attempts, "hash": new_hash()},
      )
      return len(taken.all())

    unsent = await insert("reminder", [second])
    assert await retry(1) == 1
    assert await retry(1) == 0
    # Leased: even at the right try, nobody else takes it until the lease lapses.
    assert await retry(2) == 0
    await session.execute(text("UPDATE supplier_invoice_attest_batches SET send_lease_until = now() - interval '1 minute' WHERE id = :id"), {"id": unsent})
    assert await retry(2) == 1
    # A sent mail is never tried again.
    await session.execute(
      text("UPDATE supplier_invoice_attest_batches SET mail_sent_at = now(), send_lease_until = '-infinity' WHERE id = :id"), {"id": unsent}
    )
    assert await retry(3) == 0
    # Six tries at most.
    async with refused(session, "check constraint"):
      await session.execute(text("UPDATE supplier_invoice_attest_batches SET send_attempts = 7 WHERE id = :id"), {"id": unsent})

    async with refused(session, "check constraint"):
      await insert("request", [first], "clear-token")
    async with refused(session, "check constraint"):
      await insert("nudge", [first])
    async with refused(session, "check constraint"):
      await insert("request", [])
    async with refused(session, "check constraint"):
      await insert("request", [first] * 201)
    token_hash = new_hash()
    await insert("request", [first], token_hash)
    async with refused(session, "duplicate key"):
      await insert("request", [second], token_hash)

    other = await seed_company(session)
    assert await count_in_scope(session, SupplierInvoiceAttestBatch, s.user_id, s.company_id) == 4
    assert await count_in_scope(session, SupplierInvoiceAttestBatch, other.user_id, other.company_id) == 0


class TestSupplierInvoiceAttestMailState:
  async def test_holds_one_row_per_invoice_queued_now_and_asked_for_nothing_yet(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await seed_invoice(session, s.company_id, s.user_id)
    queue = "INSERT INTO supplier_invoice_attest_mail_state (supplier_invoice_id, company_id) VALUES (:id, :c)"
    params = {"id": invoice_id, "c": s.company_id}
    await session.execute(text(queue), params)
    # A second registration event keeps the first row (the queue's upsert does nothing).
    async with refused(session, "duplicate key"):
      await session.execute(text(queue), params)
    await session.execute(text(f"{queue} ON CONFLICT (supplier_invoice_id) DO NOTHING"), params)
    rows = await session.execute(
      text("SELECT queued_at > now() - interval '1 minute' AS queued, asked_at FROM supplier_invoice_attest_mail_state WHERE supplier_invoice_id = :id"),
      {"id": invoice_id},
    )
    assert [tuple(row) for row in rows] == [(True, None)]

    async def claim() -> int:
      """The jobs' claim: only the first run marks the row."""
      claimed = await session.execute(
        text("""
          UPDATE supplier_invoice_attest_mail_state SET asked_at = now() WHERE supplier_invoice_id = :id AND asked_at IS NULL
          RETURNING supplier_invoice_id
        """),
        {"id": invoice_id},
      )
      return len(claimed.all())

    assert await claim() == 1
    assert await claim() == 0

    other = await seed_company(session)
    assert await count_in_scope(session, SupplierInvoiceAttestMailState, s.user_id, s.company_id) == 1
    assert await count_in_scope(session, SupplierInvoiceAttestMailState, other.user_id, other.company_id) == 0
