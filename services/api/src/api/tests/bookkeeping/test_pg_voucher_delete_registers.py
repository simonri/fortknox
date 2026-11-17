"""Port of tests/pg/voucher-delete-registers.pg.test.ts (13 cases): delete_last_voucher (migration 20260920190000,
ported as api.bookkeeping.journal_rpc.delete_last_voucher, reached through the engine): a register row whose state
asserts that a verifikat exists must not outlive that verifikat.

expense_claims.journal_entry_id, supplier_invoice_payments.journal_entry_id and supplier_invoices.payment_journal_entry_id
are all ON DELETE SET NULL. Deleting the voucher therefore used to "forget" the link and leave the row standing: a paid
invoice that was never booked, a payment row with nothing behind it, an utlägg debt to the owner with no verifikat.
The registers are found by those FK columns, never by the entry's source_type, because one verifikat can back several
registers while source_type names only one. `as_user` is Accounted's withUserContext.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.tests.fixtures.pg import (
  DEFAULT_LINES,
  Line,
  Seeded,
  as_user,
  insert_company_member,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_supplier(session: AsyncSession, s: Seeded) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO public.suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Kiosken AB')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  return supplier_id


async def insert_supplier_invoice(
  session: AsyncSession,
  s: Seeded,
  supplier_id: UUID,
  *,
  total: int,
  paid_amount: int,
  status: str,
  paid_privately: bool = False,
  approved: bool = False,
  due_in_days: int = 30,
  payment_entry_id: UUID | None = None,
) -> UUID:
  """Due dates are relative to the database clock: the revert picks 'overdue' from CURRENT_DATE, so a literal date
  would flip the expected status the day it passes."""
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, subtotal, vat_amount, total,
         paid_amount, remaining_amount, status, paid_at, paid_with_private_funds,
         approved_at, payment_journal_entry_id)
      VALUES (:id, :u, :c, :sup, floor(random() * 1000000)::int, :num,
              CURRENT_DATE - 10, CURRENT_DATE + CAST(:due AS int), :total, 0, :total,
              CAST(:paid AS numeric), :remaining, :status, CASE WHEN CAST(:paid AS numeric) > 0 THEN now() ELSE NULL END, :private,
              CASE WHEN :approved THEN now() ELSE NULL END, :pje)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "sup": supplier_id,
      "num": f"F-{str(invoice_id)[:8]}",
      "due": due_in_days,
      "total": total,
      "paid": paid_amount,
      "remaining": Decimal(total - paid_amount),
      "status": status,
      "private": paid_privately,
      "approved": approved,
      "pje": payment_entry_id,
    },
  )
  return invoice_id


async def insert_supplier_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, entry_id: UUID, amount: int, transaction_id: UUID | None = None) -> UUID:
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.supplier_invoice_payments
        (id, user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id, transaction_id)
      VALUES (:id, :u, :c, :inv, CURRENT_DATE, :amount, :je, :tx)
    """),
    {"id": payment_id, "u": s.user_id, "c": s.company_id, "inv": invoice_id, "amount": amount, "je": entry_id, "tx": transaction_id},
  )
  return payment_id


async def insert_claim(session: AsyncSession, s: Seeded, amount: int) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.expense_claims
        (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account)
      VALUES (:id, :c, :u, 'Ägare', 'Kvitto kiosken', CURRENT_DATE - 10, :amount, 0, '5410')
    """),
    {"id": claim_id, "c": s.company_id, "u": s.user_id, "amount": amount},
  )
  return claim_id


async def insert_document(session: AsyncSession, s: Seeded, entry_id: UUID) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.document_attachments
        (id, user_id, company_id, journal_entry_id, file_name, mime_type,
         file_size_bytes, storage_path, sha256_hash, upload_source, is_current_version)
      VALUES (:id, :u, :c, :je, 'kvitto.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload', true)
    """),
    {"id": document_id, "u": s.user_id, "c": s.company_id, "je": entry_id, "path": f"docs/{document_id}.pdf", "sha": document_id.hex.ljust(64, "0")},
  )
  return document_id


async def posted(
  session: AsyncSession,
  s: Seeded,
  voucher_number: int,
  *,
  source_type: str = "manual",
  source_id: UUID | None = None,
  lines: Sequence[Line] = DEFAULT_LINES,
) -> UUID:
  return await insert_posted_journal_entry(
    session, s, voucher_series="A", voucher_number=voucher_number, source_type=source_type, source_id=source_id, lines=lines
  )


async def delete_voucher(session: AsyncSession, s: Seeded, entry_id: UUID) -> dict[str, Any]:
  return await engine.delete_last_voucher(session, s.company_id, str(entry_id))


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""
        SELECT status, paid_amount::float8 AS paid_amount, remaining_amount::float8 AS remaining_amount,
               paid_at IS NOT NULL AS has_paid_at, payment_journal_entry_id, paid_with_private_funds
          FROM public.supplier_invoices WHERE id = :id
      """),
        {"id": invoice_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def count(session: AsyncSession, sql: str, **params: Any) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {sql}"), params)).scalar_one())


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


UNPAID: dict[str, Any] = {
  "paid_amount": 0,
  "has_paid_at": False,
  "payment_journal_entry_id": None,
  "paid_with_private_funds": False,
}


@dataclass(slots=True)
class PrivatelyPaid:
  seed: Seeded
  claim_id: UUID
  entry_id: UUID
  invoice_id: UUID
  payment_id: UUID
  document_id: UUID
  inbox_item_id: UUID


async def seed_privately_paid_supplier_invoice(session: AsyncSession, *, due_in_days: int = 30) -> PrivatelyPaid:
  """The state POST /api/supplier-invoices leaves behind for paid_with_private_funds: ONE verifikat (source_type
  'expense_claim') backing THREE registers: the utlägg, the invoice's payment row, and the invoice's own paid state.
  Plus the inbox item it was created from and its receipt."""
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  claim_id = await insert_claim(session, seed, 40)
  entry_id = await posted(session, seed, 1, source_type="expense_claim", source_id=claim_id)
  await session.execute(text("UPDATE public.expense_claims SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": claim_id})

  invoice_id = await insert_supplier_invoice(
    session, seed, supplier_id, total=40, paid_amount=40, status="paid", paid_privately=True, payment_entry_id=entry_id, due_in_days=due_in_days
  )
  payment_id = await insert_supplier_payment(session, seed, invoice_id, entry_id, 40)
  document_id = await insert_document(session, seed, entry_id)
  inbox_item_id = (
    await session.execute(
      text("""
        INSERT INTO public.invoice_inbox_items
          (company_id, user_id, source, status, document_id, created_journal_entry_id, created_supplier_invoice_id)
        VALUES (:c, :u, 'upload', 'received', :doc, :je, :inv)
        RETURNING id
      """),
      {"c": seed.company_id, "u": seed.user_id, "doc": document_id, "je": entry_id, "inv": invoice_id},
    )
  ).scalar_one()
  return PrivatelyPaid(seed, claim_id, entry_id, invoice_id, payment_id, document_id, inbox_item_id)


# ── a privately paid supplier invoice (one verifikat, three registers) ───────────────────────────────────────────


async def test_privately_paid_leaves_no_phantom_paid_invoice_payment_row_or_utlagg_behind(session: AsyncSession) -> None:
  """The support case of 2026-09-20: register a receipt as a privately paid supplier invoice, then delete its
  verifikat. Before this migration the invoice stayed 'paid', the payment row and the utlägg both survived with a
  NULL journal_entry_id, and none of the three could be removed by the user."""
  s = await seed_privately_paid_supplier_invoice(session)

  async with as_user(session, s.seed.user_id, s.seed.company_id):
    await delete_voucher(session, s.seed, s.entry_id)
    invoice = await invoice_state(session, s.invoice_id)
    entries = await count(session, "public.journal_entries WHERE id = :id", id=s.entry_id)
    payments = await count(session, "public.supplier_invoice_payments WHERE supplier_invoice_id = :id", id=s.invoice_id)
    claims = await count(session, "public.expense_claims WHERE id = :id", id=s.claim_id)

  assert entries == 0
  # An ordinary unpaid, unbooked invoice again: the one shape the supplier-invoice DELETE route and its "Ta bort"
  # menu item accept. 'registered', not 'approved': nobody ever attested this invoice.
  assert invoice == {**UNPAID, "status": "registered", "remaining_amount": 40}
  assert payments == 0
  assert claims == 0


async def test_privately_paid_lets_the_invoice_be_deleted_afterwards_releasing_the_inbox_item_and_keeping_the_receipt(
  session: AsyncSession,
) -> None:
  """What the customer actually wants: "this registration was a mistake, make it go away", and then book the receipt
  the right way. Once the invoice is unpaid with no payment row it is deletable, and the FKs release the inbox item.
  The receipt is never deleted."""
  s = await seed_privately_paid_supplier_invoice(session)

  async with as_user(session, s.seed.user_id, s.seed.company_id):
    await delete_voucher(session, s.seed, s.entry_id)
    after_voucher = await rows(
      session, "SELECT created_journal_entry_id, created_supplier_invoice_id FROM public.invoice_inbox_items WHERE id = :id", id=s.inbox_item_id
    )
    await session.execute(text("DELETE FROM public.supplier_invoices WHERE id = :id AND company_id = :c"), {"id": s.invoice_id, "c": s.seed.company_id})
    after_invoice = await rows(
      session,
      "SELECT created_journal_entry_id, created_supplier_invoice_id, document_id FROM public.invoice_inbox_items WHERE id = :id",
      id=s.inbox_item_id,
    )
    document = await rows(session, "SELECT journal_entry_id FROM public.document_attachments WHERE id = :id", id=s.document_id)

  # While the invoice exists the item stays tied to it, so a second invoice cannot be created from the same item.
  assert after_voucher == [{"created_journal_entry_id": None, "created_supplier_invoice_id": s.invoice_id}]
  # Both links NULL is "unprocessed": bookable again, as a kvitto this time.
  assert after_invoice == [{"created_journal_entry_id": None, "created_supplier_invoice_id": None, "document_id": s.document_id}]
  assert document == [{"journal_entry_id": None}]


async def test_privately_paid_reverts_a_past_due_invoice_to_overdue_as_the_daily_cron_would(session: AsyncSession) -> None:
  s = await seed_privately_paid_supplier_invoice(session, due_in_days=-5)

  async with as_user(session, s.seed.user_id, s.seed.company_id):
    await delete_voucher(session, s.seed, s.entry_id)
    invoice = await invoice_state(session, s.invoice_id)

  assert invoice == {**UNPAID, "status": "overdue", "remaining_amount": 40}


# ── refuses before deleting when the utlägg carries payout state ─────────────────────────────────────────────────
# The route could only log this after the RPC had committed, leaving a PAID claim with no verifikat. Refusing here
# keeps all three registers and the verifikat exactly as they were.


async def test_refuses_when_the_utlagg_is_on_a_payout_batch_and_changes_nothing(session: AsyncSession) -> None:
  s = await seed_privately_paid_supplier_invoice(session)
  batch_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.expense_payout_batches
        (id, company_id, user_id, claimant_name, payout_date, cash_account, liability_account, total_sek)
      VALUES (:id, :c, :u, 'Ägare', CURRENT_DATE, '1930', '2018', 40)
    """),
    {"id": batch_id, "c": s.seed.company_id, "u": s.seed.user_id},
  )
  await session.execute(text("UPDATE public.expense_claims SET payout_batch_id = :b, status = 'paid' WHERE id = :id"), {"b": batch_id, "id": s.claim_id})

  with pytest.raises(RpcError, match="utlägget är redan utbetalt"):
    async with as_user(session, s.seed.user_id, s.seed.company_id):
      await delete_voucher(session, s.seed, s.entry_id)

  assert await rows(session, "SELECT status FROM public.journal_entries WHERE id = :id", id=s.entry_id) == [{"status": "posted"}]
  assert await rows(session, "SELECT status, payment_journal_entry_id FROM public.supplier_invoices WHERE id = :id", id=s.invoice_id) == [
    {"status": "paid", "payment_journal_entry_id": s.entry_id}
  ]
  assert await rows(session, "SELECT journal_entry_id FROM public.supplier_invoice_payments WHERE id = :id", id=s.payment_id) == [
    {"journal_entry_id": s.entry_id}
  ]
  assert await rows(session, "SELECT status, journal_entry_id FROM public.expense_claims WHERE id = :id", id=s.claim_id) == [
    {"status": "paid", "journal_entry_id": s.entry_id}
  ]


async def test_refuses_when_the_utlagg_is_on_a_payslip_line_draft_included(session: AsyncSession) -> None:
  s = await seed_privately_paid_supplier_invoice(session)
  employee_id = (
    await session.execute(
      text("""
        INSERT INTO public.employees
          (company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
           employment_type, employment_start, employment_degree, salary_type)
        VALUES (:c, :u, 'Anna', 'Anställd', :pnr, '1234', 'employee', '2026-01-01', 100, 'monthly')
        RETURNING id
      """),
      {"c": s.seed.company_id, "u": s.seed.user_id, "pnr": f"19900101{random.randint(1000, 9999)}"},
    )
  ).scalar_one()
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 6, '2026-06-25', 'draft')
    """),
    {"id": run_id, "c": s.seed.company_id, "u": s.seed.user_id},
  )
  sre_id = (
    await session.execute(
      text("""
        INSERT INTO public.salary_run_employees
          (salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type)
        VALUES (:run, :emp, :c, 100, 30000, 'monthly')
        RETURNING id
      """),
      {"run": run_id, "emp": employee_id, "c": s.seed.company_id},
    )
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO public.salary_line_items
        (salary_run_employee_id, company_id, item_type, description, amount,
         is_taxable, is_avgift_basis, is_vacation_basis, account_number, source_expense_claim_id)
      VALUES (:sre, :c, 'expense_reimbursement', 'Utlägg: Kvitto', 40, false, false, false, '2820', :claim)
    """),
    {"sre": sre_id, "c": s.seed.company_id, "claim": s.claim_id},
  )

  with pytest.raises(RpcError, match="utlägget ligger på ett lönebesked"):
    async with as_user(session, s.seed.user_id, s.seed.company_id):
      await delete_voucher(session, s.seed, s.entry_id)

  assert await rows(session, "SELECT status FROM public.journal_entries WHERE id = :id", id=s.entry_id) == [{"status": "posted"}]


# ── ordinary supplier payment vouchers ───────────────────────────────────────────────────────────────────────────


async def test_reverts_an_approved_invoice_to_approved_and_releases_its_bank_line(session: AsyncSession) -> None:
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  invoice_id = await insert_supplier_invoice(session, seed, supplier_id, total=1500, paid_amount=1500, status="paid", approved=True)
  entry_id = await posted(
    session,
    seed,
    1,
    source_type="supplier_invoice_paid",
    source_id=invoice_id,
    lines=[Line("2440", debit_amount=1500), Line("1930", credit_amount=1500)],
  )
  await session.execute(text("UPDATE public.supplier_invoices SET payment_journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": invoice_id})
  transaction_id = await insert_transaction(session, seed.company_id, seed.user_id, amount=-1500, journal_entry_id=entry_id)
  await session.execute(
    text("UPDATE public.transactions SET supplier_invoice_id = :inv, is_business = true, category = 'expense_other' WHERE id = :id"),
    {"inv": invoice_id, "id": transaction_id},
  )
  await insert_supplier_payment(session, seed, invoice_id, entry_id, 1500, transaction_id)

  async with as_user(session, seed.user_id, seed.company_id):
    await delete_voucher(session, seed, entry_id)
    tx = await rows(session, "SELECT journal_entry_id, supplier_invoice_id, is_business, category FROM public.transactions WHERE id = :id", id=transaction_id)
    invoice = await invoice_state(session, invoice_id)

  assert invoice == {**UNPAID, "status": "approved", "remaining_amount": 1500}
  # Back in the inbox: the pointer clears by FK, the rest had to be released.
  assert tx == [{"journal_entry_id": None, "supplier_invoice_id": None, "is_business": None, "category": None}]


async def test_reverts_only_the_deleted_payment_an_earlier_part_payment_stands(session: AsyncSession) -> None:
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  invoice_id = await insert_supplier_invoice(session, seed, supplier_id, total=1000, paid_amount=1000, status="paid", approved=True)
  first = await posted(session, seed, 1, source_type="supplier_invoice_paid", source_id=invoice_id)
  second = await posted(session, seed, 2, source_type="supplier_invoice_paid", source_id=invoice_id)
  await session.execute(text("UPDATE public.supplier_invoices SET payment_journal_entry_id = :je WHERE id = :id"), {"je": second, "id": invoice_id})
  first_payment = await insert_supplier_payment(session, seed, invoice_id, first, 400)
  await insert_supplier_payment(session, seed, invoice_id, second, 600)

  async with as_user(session, seed.user_id, seed.company_id):
    await delete_voucher(session, seed, second)
    left = await rows(session, "SELECT id FROM public.supplier_invoice_payments WHERE supplier_invoice_id = :id", id=invoice_id)
    invoice = await invoice_state(session, invoice_id)

  assert {k: invoice[k] for k in ("status", "paid_amount", "remaining_amount", "has_paid_at")} == {
    "status": "partially_paid",
    "paid_amount": 400,
    "remaining_amount": 600,
    "has_paid_at": True,
  }
  assert left == [{"id": first_payment}]


async def test_reverts_every_invoice_on_a_batch_voucher(session: AsyncSession) -> None:
  """The open finding on PR #2688: match_batch_allocate books ONE entry with source_id NULL and one payment row per
  invoice. A source_id-keyed sync returned early, so neither invoice was ever restored. Found by FK, both are."""
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  a = await insert_supplier_invoice(session, seed, supplier_id, total=300, paid_amount=300, status="paid", approved=True)
  b = await insert_supplier_invoice(session, seed, supplier_id, total=700, paid_amount=700, status="paid", approved=True)
  entry_id = await posted(session, seed, 1, source_type="supplier_invoice_paid", source_id=None)
  await session.execute(text("UPDATE public.supplier_invoices SET payment_journal_entry_id = :je WHERE id = ANY(:ids)"), {"je": entry_id, "ids": [a, b]})
  await insert_supplier_payment(session, seed, a, entry_id, 300)
  await insert_supplier_payment(session, seed, b, entry_id, 700)

  async with as_user(session, seed.user_id, seed.company_id):
    await delete_voucher(session, seed, entry_id)
    state_a = await invoice_state(session, a)
    state_b = await invoice_state(session, b)

  assert state_a == {**UNPAID, "status": "approved", "remaining_amount": 300}
  assert state_b == {**UNPAID, "status": "approved", "remaining_amount": 700}


async def test_reverts_a_cash_payment_in_full_it_books_no_payment_row(session: AsyncSession) -> None:
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  invoice_id = await insert_supplier_invoice(session, seed, supplier_id, total=250, paid_amount=250, status="paid")
  entry_id = await posted(session, seed, 1, source_type="supplier_invoice_cash_payment", source_id=invoice_id)
  await session.execute(text("UPDATE public.supplier_invoices SET payment_journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": invoice_id})

  async with as_user(session, seed.user_id, seed.company_id):
    await delete_voucher(session, seed, entry_id)
    invoice = await invoice_state(session, invoice_id)

  assert invoice == {**UNPAID, "status": "registered", "remaining_amount": 250}


async def test_leaves_an_unrelated_paid_invoice_alone(session: AsyncSession) -> None:
  seed = await seed_company(session)
  supplier_id = await insert_supplier(session, seed)
  other = await insert_supplier_invoice(session, seed, supplier_id, total=90, paid_amount=90, status="paid", approved=True)
  entry_id = await posted(session, seed, 1)

  async with as_user(session, seed.user_id, seed.company_id):
    await delete_voucher(session, seed, entry_id)
    invoice = await invoice_state(session, other)

  assert {k: invoice[k] for k in ("status", "paid_amount", "remaining_amount")} == {"status": "paid", "paid_amount": 90, "remaining_amount": 0}


# ── the legal protections are not weakened ───────────────────────────────────────────────────────────────────────


async def test_records_the_register_effects_in_the_audit_snapshot(session: AsyncSession) -> None:
  """BFNAR 2013:2 p. 9.16: the deletion and what it took with it stay traceable. supplier_invoice_payments has no audit
  trigger of its own, so the removed row is kept whole in the delete's snapshot."""
  s = await seed_privately_paid_supplier_invoice(session)

  async with as_user(session, s.seed.user_id, s.seed.company_id):
    await delete_voucher(session, s.seed, s.entry_id)
    # journal_entries also has a generic audit trigger that logs the bare row. The RPC's own row is the snapshot with
    # lines and effects.
    snapshots = (
      (
        await session.execute(
          text("""
          SELECT old_state FROM public.audit_log
           WHERE table_name = 'journal_entries' AND record_id = :id AND action = 'DELETE'
             AND description LIKE '%delete_last_voucher RPC%'
        """),
          {"id": s.entry_id},
        )
      )
      .scalars()
      .all()
    )

  assert len(snapshots) == 1
  old_state = snapshots[0]
  assert old_state["id"] == str(s.entry_id)
  assert old_state["voucher_series"] == "A"
  assert old_state["voucher_number"] == 1
  effects = old_state["register_effects"]
  assert effects["removed_expense_claim_ids"] == [str(s.claim_id)]
  assert effects["reverted_supplier_invoice_ids"] == [str(s.invoice_id)]
  # toMatchObject: each removed payment carries at least its id and invoice
  assert [{"id": p["id"], "supplier_invoice_id": p["supplier_invoice_id"]} for p in effects["removed_supplier_payments"]] == [
    {"id": str(s.payment_id), "supplier_invoice_id": str(s.invoice_id)}
  ]
  assert isinstance(old_state["lines"], list)


async def test_still_refuses_a_voucher_that_is_not_the_last_in_its_series(session: AsyncSession) -> None:
  s = await seed_privately_paid_supplier_invoice(session)
  await posted(session, s.seed, 2)

  with pytest.raises(RpcError, match="Kan bara radera det sista verifikatet"):
    async with as_user(session, s.seed.user_id, s.seed.company_id):
      await delete_voucher(session, s.seed, s.entry_id)


async def test_still_refuses_a_member_who_is_not_owner_or_admin(session: AsyncSession) -> None:
  s = await seed_privately_paid_supplier_invoice(session)
  member = await insert_user(session)
  await insert_company_member(session, s.seed.company_id, member, role="member")

  with pytest.raises(RpcError, match="Only company owners and admins"):
    async with as_user(session, member, s.seed.company_id):
      await delete_voucher(session, s.seed, s.entry_id)
