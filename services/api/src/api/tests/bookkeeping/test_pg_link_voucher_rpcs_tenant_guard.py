"""Port of tests/pg/link-voucher-rpcs-tenant-guard.pg.test.ts (migration 20260615120000_link_voucher_rpcs_tenant_guard):
link_invoice_to_voucher and link_supplier_invoice_to_voucher were SECURITY DEFINER and executable by any signed-in
user, so the guard admits a signed-in caller only to its own companies, while the trusted server path (no user in the
session, Accounted's service role and superuser) is untouched. For a signed-in caller its own user, not p_user_id, is
the payment row's user (GDPR Art. 32).

Both RPCs are other modules' python_service (invoicing's and purchasing's PortStubs until those land), so every case
is needs_stub with its full scenario. Accounted's withUserContext is as_user here.
"""

import random
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.service import link_invoice_to_voucher
from api.supplier_invoices.service import link_supplier_invoice_to_voucher
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_link_invoice = pytest.mark.usefixtures()  # api.invoices.service.link_invoice_to_voucher is ported (invoicing.api.01)
needs_link_supplier_invoice = pytest.mark.needs_stub("api.supplier_invoices.service.link_supplier_invoice_to_voucher")

_arrival_seq = 0


async def seed_customer_invoice(session: AsyncSession, s: Seeded, total: int = 1000) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, DATE '2026-04-01', DATE '2026-05-01', 'SEK', :total, 0, :total,
              'standard_25', 25, 'sent', 0, :total)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "total": total},
  )
  return invoice_id


async def seed_supplier_invoice(session: AsyncSession, s: Seeded, total: int = 1000) -> UUID:
  global _arrival_seq
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  _arrival_seq += 1
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment,
         reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, DATE '2026-04-01', DATE '2026-05-01', DATE '2026-04-01',
              'approved', 'SEK', :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "arrival": _arrival_seq, "number": f"LF-{_arrival_seq}", "total": total},
  )
  return invoice_id


async def seed_posted_voucher(session: AsyncSession, s: Seeded, side: str, amount: int = 1000) -> UUID:
  """A posted voucher crediting 1510 (AR settle) or debiting 244x (AP settle)."""
  lines = (
    (Line("1930", debit_amount=amount), Line("1510", credit_amount=amount))
    if side == "ar"
    else (Line("2440", debit_amount=amount), Line("1930", credit_amount=amount))
  )
  return await insert_posted_journal_entry(
    session, s, voucher_number=random.randint(1, 99999), entry_date=date(2026, 5, 5), description="Betalning", source_type="manual", lines=lines
  )


async def link_invoice(session: AsyncSession, invoice_id: UUID, voucher_id: UUID, user_id: UUID, company_id: UUID, notes: str | None = None) -> dict[str, Any]:
  return await link_invoice_to_voucher(session, invoice_id, voucher_id, user_id, company_id, notes)


class TestVoucherLinkWriteRpcsTenantGuard:
  @needs_link_invoice
  async def test_blocks_a_signed_in_non_member_from_linking_another_companys_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_id = await seed_customer_invoice(session, a)
    voucher_id = await seed_posted_voucher(session, a, "ar")

    # A member of company B probing company A: the guard fires before any data access and answers like a missing invoice.
    async with as_user(session, b.user_id):
      result = await link_invoice(session, invoice_id, voucher_id, b.user_id, a.company_id)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_INVOICE_NOT_FOUND")

    # Nothing was mutated on the cross-tenant attempt.
    assert (await session.execute(text("SELECT status FROM invoices WHERE id = :id"), {"id": invoice_id})).scalar_one() == "sent"
    assert (await session.execute(text("SELECT id FROM invoice_payments WHERE invoice_id = :id"), {"id": invoice_id})).all() == []

    # A member of company A still links through the same path. The spoofed p_user_id is ignored for a signed-in
    # caller: its own user is the payment row's.
    async with as_user(session, a.user_id):
      result = await link_invoice(session, invoice_id, voucher_id, uuid4(), a.company_id)
      assert (result["ok"], result["invoice_status"]) == (True, "paid")
      payments = (await session.execute(text("SELECT user_id FROM invoice_payments WHERE invoice_id = :id"), {"id": invoice_id})).scalars().all()
      assert payments == [a.user_id]

  @needs_link_supplier_invoice
  async def test_blocks_a_signed_in_non_member_from_linking_another_companys_supplier_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    supplier_invoice_id = await seed_supplier_invoice(session, a)
    voucher_id = await seed_posted_voucher(session, a, "ap")

    async with as_user(session, b.user_id):
      result = await link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, b.user_id, a.company_id, None)
    assert (result["ok"], result["code"]) == (False, "LINK_SI_VOUCHER_INVOICE_NOT_FOUND")
    assert (await session.execute(text("SELECT status FROM supplier_invoices WHERE id = :id"), {"id": supplier_invoice_id})).scalar_one() == "approved"

    async with as_user(session, a.user_id):
      result = await link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, a.user_id, a.company_id, None)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")

  @needs_link_invoice
  async def test_the_trusted_server_path_with_no_user_bypasses_the_guard(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    invoice_id = await seed_customer_invoice(session, a)
    voucher_id = await seed_posted_voucher(session, a, "ar")
    # No user in the session: the trusted bypass the server paths rely on.
    result = await link_invoice(session, invoice_id, voucher_id, a.user_id, a.company_id)
    assert (result["ok"], result["invoice_status"]) == (True, "paid")

  @needs_link_invoice
  async def test_rejects_notes_longer_than_the_2000_char_cap_for_all_callers(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    invoice_id = await seed_customer_invoice(session, a)
    voucher_id = await seed_posted_voucher(session, a, "ar")
    result = await link_invoice(session, invoice_id, voucher_id, a.user_id, a.company_id, "x" * 2001)
    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_NOTES_TOO_LONG")
