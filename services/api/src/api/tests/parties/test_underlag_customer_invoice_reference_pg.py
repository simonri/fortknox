"""Port of tests/pg/underlag-customer-invoice-reference.pg.test.ts (9 cases): customer-invoice hänvisning in the
missing-underlag predicate (#2298, migration 20260906135702).

BFL 5 kap 7 §: a verifikation may satisfy the underlag requirement by hänvisning till underlag. An entry that a
register invoice points at is backed by that invoice: the invoice Accounted issued IS the verifikation for the sale,
and the payment row identifies the inbetalning. Both links are written on the invoice side only
(invoices.journal_entry_id, invoice_payments.journal_entry_id), so a SIE-imported or manual verifikat that an invoice
was matched to afterwards keeps its own source_type and must be resolved from the link, never by rewriting the posted
entry.

The surfaces are api.bookkeeping.verifikat_without_documents (ported early by bookkeeping.tests.03) and
api.transactions.service.transactions_without_documents; the list filter case needs bookkeeping's
list_verifikat_missing_underlag. Accounted built the scenario once in beforeAll; here each test builds it in its
own transaction (`world`), with the same entries and links.
"""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import service as bookkeeping_service
from api.bookkeeping.verifikat_without_documents import verifikat_without_documents
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions import service as transactions_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES = (Line("1930", debit_amount=10000), Line("3308", credit_amount=10000))


async def verifikat_surface(session: AsyncSession, company_id: UUID) -> list[str]:
  result = await verifikat_without_documents(session, company_id, None, 0, 100, 0)
  assert result["ok"] is True
  return [str(v["journal_entry_id"]) for v in result.get("verifikat", [])]  # type: ignore[typeddict-item]


async def transactions_surface(session: AsyncSession, company_id: UUID) -> list[str]:
  result = await transactions_service.transactions_without_documents(session, company_id, None, 100, 0)
  assert result["ok"] is True
  return [str(t["journal_entry_id"]) for t in result.get("transactions", [])]


async def insert_customer_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, journal_entry_id: UUID | None = None, status: str = "sent") -> UUID:
  """Defaults to 'sent' (issued). 'draft' / 'cancelled' are no document."""
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO public.customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'EU Kund GmbH', 'eu_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO public.invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status,
         paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, '2026-06-01', '2026-06-30', 'SEK',
              10000, 0, 10000, 'reverse_charge', 0, :status, 0, 10000, :je)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "status": status, "je": journal_entry_id},
  )
  return invoice_id


async def link_as_payment(session: AsyncSession, user_id: UUID, company_id: UUID, invoice_id: UUID, journal_entry_id: UUID) -> None:
  """The row link_invoice_to_voucher writes: the voucher becomes the invoice's payment."""
  await session.execute(
    text("""
      INSERT INTO public.invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :i, '2026-06-10', 10000, 'SEK', :je)
    """),
    {"u": user_id, "c": company_id, "i": invoice_id, "je": journal_entry_id},
  )


@dataclass(frozen=True, slots=True)
class World:
  company_id: UUID
  je_import_linked: str  # SIE-imported sale, invoice matched to it -> covered
  je_import_loose: str  # SIE-imported sale, nothing points at it -> missing
  je_manual_registered: str  # manual booking the invoice register links directly -> covered
  je_bank_linked: str  # bank-driven entry, invoice matched to it -> covered on BOTH surfaces
  je_import_foreign_link: str  # linked only from ANOTHER company's invoice -> still missing
  je_manual_cancelled_link: str  # a CANCELLED invoice points at it: no document -> still missing
  je_import_cancelled_payment: str  # payment row of a CANCELLED invoice -> still missing


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)

  # The importer's shape for an EU service sale under kontantmetoden: debit bank, credit 3308. Source type 'import'
  # is in the needs-doc list.
  async def mk_je(n: int, source_type: str) -> UUID:
    entry_date = date(2026, 6, n)
    description = f"{source_type} {n}"
    if source_type != "bank_transaction":
      return await insert_posted_journal_entry(
        session, s, voucher_number=n, lines=LINES, entry_date=entry_date, description=description, source_type=source_type
      )
    transaction_id = await insert_transaction(session, s.company_id, s.user_id, amount=10000, transaction_date=entry_date)
    entry_id = await insert_posted_bank_journal_entry(
      session, s, transaction_id=transaction_id, voucher_number=n, lines=LINES, entry_date=entry_date, description=description
    )
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"t": transaction_id, "je": entry_id})
    return entry_id

  je_import_linked = await mk_je(1, "import")
  je_import_loose = await mk_je(2, "import")
  je_manual_registered = await mk_je(3, "manual")
  je_bank_linked = await mk_je(4, "bank_transaction")
  je_import_foreign_link = await mk_je(5, "import")
  je_manual_cancelled_link = await mk_je(6, "manual")
  je_import_cancelled_payment = await mk_je(7, "import")

  linked_invoice = await insert_customer_invoice(session, s.user_id, s.company_id)
  await link_as_payment(session, s.user_id, s.company_id, linked_invoice, je_import_linked)

  await insert_customer_invoice(session, s.user_id, s.company_id, je_manual_registered)

  # Non-issued invoices: the link row exists but no document does, the counterpart of an unanchored supplier document.
  # A draft never holds a verifikat (invoices_draft_has_no_verifikat), so the direct link is a cancelled invoice's.
  await insert_customer_invoice(session, s.user_id, s.company_id, je_manual_cancelled_link, status="cancelled")
  cancelled_invoice = await insert_customer_invoice(session, s.user_id, s.company_id, status="cancelled")
  await link_as_payment(session, s.user_id, s.company_id, cancelled_invoice, je_import_cancelled_payment)

  bank_invoice = await insert_customer_invoice(session, s.user_id, s.company_id)
  await link_as_payment(session, s.user_id, s.company_id, bank_invoice, je_bank_linked)

  # Another tenant's invoice pointing at this company's entry: the FK allows it, the predicate must not honour it.
  other: Seeded = await seed_company(session)
  foreign_invoice = await insert_customer_invoice(session, other.user_id, other.company_id)
  await link_as_payment(session, other.user_id, other.company_id, foreign_invoice, je_import_foreign_link)

  return World(
    s.company_id,
    str(je_import_linked),
    str(je_import_loose),
    str(je_manual_registered),
    str(je_bank_linked),
    str(je_import_foreign_link),
    str(je_manual_cancelled_link),
    str(je_import_cancelled_payment),
  )


class TestCustomerInvoiceHanvisning:
  async def test_an_imported_verifikat_matched_to_a_register_invoice_through_invoice_payments_is_not_missing_underlag(
    self, session: AsyncSession, world: World
  ) -> None:
    assert world.je_import_linked not in await verifikat_surface(session, world.company_id)

  async def test_the_same_imported_shape_without_a_link_still_is(self, session: AsyncSession, world: World) -> None:
    """Needs-doc source type, no hänvisning."""
    assert world.je_import_loose in await verifikat_surface(session, world.company_id)

  async def test_a_manual_verifikat_the_register_points_at_through_invoices_journal_entry_id_is_not_missing_underlag(
    self, session: AsyncSession, world: World
  ) -> None:
    assert world.je_manual_registered not in await verifikat_surface(session, world.company_id)

  async def test_a_link_from_another_company_does_not_silence_the_entry(self, session: AsyncSession, world: World) -> None:
    assert world.je_import_foreign_link in await verifikat_surface(session, world.company_id)

  async def test_a_bank_driven_entry_matched_to_an_invoice_leaves_both_surfaces_so_the_subset_invariant_holds(
    self, session: AsyncSession, world: World
  ) -> None:
    ver = await verifikat_surface(session, world.company_id)
    tx = await transactions_surface(session, world.company_id)
    assert world.je_bank_linked not in ver
    assert world.je_bank_linked not in tx
    for entry_id in tx:
      assert entry_id in ver

  async def test_a_cancelled_invoice_pointing_at_the_entry_is_no_underlag_still_missing(self, session: AsyncSession, world: World) -> None:
    assert world.je_manual_cancelled_link in await verifikat_surface(session, world.company_id)

  async def test_a_payment_row_of_a_cancelled_invoice_is_no_underlag_still_missing(self, session: AsyncSession, world: World) -> None:
    assert world.je_import_cancelled_payment in await verifikat_surface(session, world.company_id)

  async def test_the_full_verdict_exactly_the_unlinked_foreign_linked_and_non_issued_linked_entries_remain(self, session: AsyncSession, world: World) -> None:
    ids = await verifikat_surface(session, world.company_id)
    assert sorted(ids) == sorted([world.je_import_loose, world.je_import_foreign_link, world.je_manual_cancelled_link, world.je_import_cancelled_payment])

  @pytest.mark.needs_stub("api.bookkeeping.service.list_verifikat_missing_underlag")
  async def test_the_verifikat_list_filter_reaches_the_same_verdict(self, session: AsyncSession, world: World) -> None:
    """list_verifikat_missing_underlag (crm#1390)."""
    r = await bookkeeping_service.list_verifikat_missing_underlag(session, world.company_id, limit=1000)
    assert r["ok"] is True
    badge = await verifikat_surface(session, world.company_id)
    assert sorted(str(i) for i in r["ids"]) == sorted(badge)
    assert r["total_count"] == len(badge)
