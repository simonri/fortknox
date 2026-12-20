"""Port of tests/pg/document-surfaces-unification.pg.test.ts.

Both missing-document surfaces implement ONE predicate: posted, needs-doc source type, no current-version
document_attachments row, no journal_entry_no_doc_required waiver, no supplier-invoice reference carrying an anchored
retained document (BFL 5 kap 7 § hänvisning); the transactions surface is a strict subset of the verifikat surface,
and the needs-doc list is pinned to NEEDS_DOC_SOURCE_TYPES.

The surfaces are bookkeeping's verifikat_without_documents and banking's transactions_without_documents (both
python_service RPCs, not ported yet), and the list is agent's; the cases that read a surface wait for those stubs
(PLAN 4.10). The two migration backfills (20260724090000 §4, 20260727180000) are run verbatim as the TS ran them: they
pin what the document triggers let a re-anchoring through. The cases that need no surface run now.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.service import NEEDS_DOC_SOURCE_TYPES
from api.bookkeeping.service import list_verifikat_missing_underlag, verifikat_without_documents
from api.money import js_round2
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  commit_checks,
  insert_cash_account,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  scalar,
  seed_company,
)
from api.transactions.service import transactions_without_documents
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VERIFIKAT_STUB = "api.bookkeeping.service.verifikat_without_documents"
TRANSACTIONS_STUB = "api.transactions.service.transactions_without_documents"
MISSING_LIST_STUB = "api.bookkeeping.service.list_verifikat_missing_underlag"


async def verifikat_surface(session: AsyncSession, company_id: UUID | None) -> dict[str, Any]:
  return await verifikat_without_documents(session, company_id, since=None, min_amount=0, limit=100, offset=0)


async def transactions_surface(session: AsyncSession, company_id: UUID | None) -> dict[str, Any]:
  return await transactions_without_documents(session, company_id, since=None, limit=100, offset=0)


async def missing_list_ids(session: AsyncSession, company_id: UUID) -> tuple[int, list[str]]:
  """The verifikat list's "saknar underlag" filter (list_verifikat_missing_underlag, crm#1390): the same predicate
  narrowed by the list's filters, none here. Every id of the set, sorted, for a set comparison with the badge's RPC."""
  r = await list_verifikat_missing_underlag(session, company_id, limit=1000)
  assert r["ok"] is True
  return r["total_count"], sorted(str(i) for i in r["ids"])


def verifikat_ids(result: dict[str, Any]) -> list[str]:
  return [str(v["journal_entry_id"]) for v in result.get("verifikat") or []]


async def surface_entry(
  session: AsyncSession,
  s: Seeded,
  *,
  voucher_number: int,
  entry_date: date,
  description: str,
  source_type: str,
  lines: tuple[Line, ...],
  cash_account_id: UUID | None = None,
) -> UUID:
  """insertDocumentSurfaceEntry: a posted entry; a bank_transaction one also gets its source transaction (the amount
  of its settlement line), booked on it."""
  if source_type != "bank_transaction":
    return await insert_posted_journal_entry(
      session, s, voucher_number=voucher_number, entry_date=entry_date, description=description, source_type=source_type, lines=lines
    )
  bank_line = next((line for line in lines if line.account_number in ("1930", "1940")), None)
  if bank_line is None:
    raise AssertionError("Bank document fixture needs its settlement line")
  amount = js_round2(Decimal(bank_line.debit_amount) - Decimal(bank_line.credit_amount))
  transaction_id = await insert_transaction(
    session, s.company_id, s.user_id, amount=amount, transaction_date=entry_date, description=description, cash_account_id=cash_account_id
  )
  entry_id = await insert_posted_bank_journal_entry(
    session, s, transaction_id=transaction_id, voucher_number=voucher_number, lines=lines, entry_date=entry_date, description=description
  )
  await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry_id, "t": transaction_id})
  return entry_id


def lines_of(amount: int, bank: str = "1930") -> tuple[Line, ...]:
  return (Line(bank, debit_amount=amount), Line("3001", credit_amount=amount))


async def attach_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None, *, is_current_version: bool = True) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, journal_entry_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source, is_current_version)
      VALUES (:id, :u, :c, :je, 'underlag.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload', :current)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "je": journal_entry_id,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
      "current": is_current_version,
    },
  )
  return document_id


async def waive(session: AsyncSession, s: Seeded, journal_entry_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason)
      VALUES (:je, :c, :u, 'internal transfer: no underlag required')
    """),
    {"je": journal_entry_id, "c": s.company_id, "u": s.user_id},
  )


async def insert_supplier(session: AsyncSession, s: Seeded) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Test Leverantör AB')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  return supplier_id


async def insert_supplier_invoice(
  session: AsyncSession,
  s: Seeded,
  supplier_id: UUID,
  arrival_number: int,
  *,
  registration_journal_entry_id: UUID | None = None,
  payment_journal_entry_id: UUID | None = None,
  document_id: UUID | None = None,
) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total, remaining_amount,
         registration_journal_entry_id, payment_journal_entry_id, document_id)
      VALUES (:id, :u, :c, :sup, :n, :number, '2026-06-01', '2026-06-30', 1000, 1000, :reg, :pay, :doc)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "sup": supplier_id,
      "n": arrival_number,
      "number": f"SI-{arrival_number}",
      "reg": registration_journal_entry_id,
      "pay": payment_journal_entry_id,
      "doc": document_id,
    },
  )
  return invoice_id


async def insert_supplier_invoice_payment(session: AsyncSession, s: Seeded, supplier_invoice_id: UUID, journal_entry_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:u, :c, :si, '2026-06-10', 500, :je)
    """),
    {"u": s.user_id, "c": s.company_id, "si": supplier_invoice_id, "je": journal_entry_id},
  )


async def anchor_of(session: AsyncSession, document_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=document_id)


@dataclass(frozen=True, slots=True)
class Matrix:
  s: Seeded
  bank_no_doc: UUID  # bank tx JE, no doc -> BOTH surfaces
  bank_with_doc: UUID  # bank tx JE, current doc -> NEITHER
  bank_waived: UUID  # bank tx JE, waived -> NEITHER
  bank_stale_doc: UUID  # bank tx JE, only a superseded doc version -> BOTH
  invoice_created: UUID  # doc-exempt source type -> NEITHER
  import_no_doc: UUID  # import JE, no tx -> verifikat surface only
  si_reg_with_doc: UUID  # SI registration JE holding the invoice doc directly -> NEITHER
  si_payment_covered: UUID  # SI payment JE, doc on the SI (registration side) -> NEITHER
  si_reg_no_doc: UUID  # SI registration JE, SI has no doc -> verifikat surface
  si_partial_covered: UUID  # SI payment JE referenced only via supplier_invoice_payments, SI doc anchored -> NEITHER
  si_pay_unanchored: UUID  # SI payment JE whose SI doc is unanchored (deletable) -> verifikat surface


async def matrix(session: AsyncSession) -> Matrix:
  s = await seed_company(session)

  async def mk(n: int, source_type: str) -> UUID:
    return await surface_entry(
      session, s, voucher_number=n, entry_date=date(2026, 6, n), description=f"{source_type} {n}", source_type=source_type, lines=lines_of(n * 100)
    )

  ids = [
    await mk(1, "bank_transaction"),
    await mk(2, "bank_transaction"),
    await mk(3, "bank_transaction"),
    await mk(4, "bank_transaction"),
    await mk(5, "invoice_created"),
    await mk(6, "import"),
    await mk(7, "supplier_invoice_registered"),
    await mk(8, "supplier_invoice_paid"),
    await mk(9, "supplier_invoice_registered"),
    await mk(10, "supplier_invoice_paid"),
    await mk(11, "supplier_invoice_paid"),
  ]
  m = Matrix(s, *ids)

  # The supplier payment also gets a bank row, so both surfaces exercise its retained-document reference.
  await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=m.si_payment_covered, transaction_date=date(2026, 6, 8), amount=800)
  await attach_document(session, s, m.bank_with_doc)
  await attach_document(session, s, m.bank_stale_doc, is_current_version=False)
  await waive(session, s, m.bank_waived)

  supplier_id = await insert_supplier(session, s)
  si_doc = await attach_document(session, s, m.si_reg_with_doc)
  await insert_supplier_invoice(
    session, s, supplier_id, 1, registration_journal_entry_id=m.si_reg_with_doc, payment_journal_entry_id=m.si_payment_covered, document_id=si_doc
  )
  await insert_supplier_invoice(session, s, supplier_id, 2, registration_journal_entry_id=m.si_reg_no_doc)
  # The partial invoice's doc is anchored on the covered registration JE, so the partial arm is exercised alone.
  si_partial_doc = await attach_document(session, s, m.si_reg_with_doc)
  si_partial = await insert_supplier_invoice(session, s, supplier_id, 3, document_id=si_partial_doc)
  await insert_supplier_invoice_payment(session, s, si_partial, m.si_partial_covered)
  si_unanchored_doc = await attach_document(session, s, None)
  await insert_supplier_invoice(session, s, supplier_id, 4, payment_journal_entry_id=m.si_pay_unanchored, document_id=si_unanchored_doc)
  return m


class TestDocumentSurfacesUnification:
  async def test_verifikat_surface_needs_doc_entries_without_current_docs_waivers_or_covering_references(self, session: AsyncSession) -> None:
    m = await matrix(session)
    res = await verifikat_surface(session, m.s.company_id)
    assert res["ok"] is True
    ids = sorted(verifikat_ids(res))
    assert ids == sorted(str(i) for i in (m.bank_no_doc, m.bank_stale_doc, m.import_no_doc, m.si_reg_no_doc, m.si_pay_unanchored))
    assert res["total_count"] == 5
    assert str(m.invoice_created) not in ids

  @pytest.mark.needs_stub(MISSING_LIST_STUB)
  async def test_the_verifikat_list_filter_finds_the_same_set_as_the_badge_arm_by_arm(self, session: AsyncSession) -> None:
    """crm#1390."""
    m = await matrix(session)
    badge = await verifikat_surface(session, m.s.company_id)
    total, ids = await missing_list_ids(session, m.s.company_id)
    assert ids == sorted(verifikat_ids(badge))
    assert total == badge["total_count"]

  async def test_supplier_invoice_references_with_an_anchored_doc_silence_both_fk_paths_and_the_partial_payment_path(self, session: AsyncSession) -> None:
    m = await matrix(session)
    ids = verifikat_ids(await verifikat_surface(session, m.s.company_id))
    assert str(m.si_reg_with_doc) not in ids
    assert str(m.si_payment_covered) not in ids
    assert str(m.si_partial_covered) not in ids
    assert str(m.si_pay_unanchored) in ids

  async def test_transactions_surface_the_bank_driven_rows_of_the_same_set(self, session: AsyncSession) -> None:
    m = await matrix(session)
    res = await transactions_surface(session, m.s.company_id)
    assert res["ok"] is True
    # bank_with_doc is out although its tx.document_id is NULL: the doc truth is document_attachments.
    assert sorted(str(t["journal_entry_id"]) for t in res["transactions"]) == sorted([str(m.bank_no_doc), str(m.bank_stale_doc)])
    assert res["transactions"][0]["transaction_id"] == res["transactions"][0]["id"]

  async def test_transactions_surface_is_a_strict_subset_of_the_verifikat_surface(self, session: AsyncSession) -> None:
    m = await matrix(session)
    ver = set(verifikat_ids(await verifikat_surface(session, m.s.company_id)))
    for row in (await transactions_surface(session, m.s.company_id)).get("transactions") or []:
      assert str(row["journal_entry_id"]) in ver, f"tx surface row {row['journal_entry_id']} missing from verifikat surface"

  async def test_pins_the_needs_doc_list_to_needs_doc_source_types_per_source_type(self, session: AsyncSession) -> None:
    s, expected = await self.one_entry_per_needs_doc_source_type(session)
    assert sorted(verifikat_ids(await verifikat_surface(session, s.company_id))) == sorted(expected)

  @pytest.mark.needs_stub(MISSING_LIST_STUB)
  async def test_pins_the_verifikat_list_filters_own_copy_of_the_needs_doc_list(self, session: AsyncSession) -> None:
    """The second half of the TS case above: the verifikat list filter carries its own copy of the needs-doc list. Split
    off so the badge half runs while the list's RPC is a stub."""
    s, expected = await self.one_entry_per_needs_doc_source_type(session)
    assert (await missing_list_ids(session, s.company_id))[1] == sorted(expected)

  async def one_entry_per_needs_doc_source_type(self, session: AsyncSession) -> tuple[Seeded, list[str]]:
    s = await seed_company(session)
    expected = []
    for voucher, source_type in enumerate(NEEDS_DOC_SOURCE_TYPES, start=1):
      expected.append(
        str(
          await surface_entry(
            session, s, voucher_number=voucher, entry_date=date(2026, 6, 15), description=source_type, source_type=source_type, lines=lines_of(100 * voucher)
          )
        )
      )
    return s, expected

  async def test_webshop_order_flagged_without_underlag_silenced_by_the_archived_orderunderlag(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    with_underlag, without_underlag = [
      await insert_posted_journal_entry(
        session, s, voucher_number=n, entry_date=date(2026, 6, 15), description=f"webshop order {n}", source_type="webshop_order", lines=lines_of(100 * n)
      )
      for n in (1, 2)
    ]
    await attach_document(session, s, with_underlag)
    res = await verifikat_surface(session, s.company_id)
    assert res["ok"] is True
    assert str(without_underlag) in verifikat_ids(res)
    assert str(with_underlag) not in verifikat_ids(res)

  async def test_inbox_item_flagged_without_underlag_silenced_by_the_linked_inbox_document_on_both_surfaces(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash_account_id = await insert_cash_account(session, s.company_id, "1930")
    with_underlag, without_underlag = [
      await insert_posted_journal_entry(
        session,
        s,
        voucher_number=n,
        entry_date=date(2026, 6, 15),
        description=f"inbox item {n}",
        source_type="inbox_item",
        lines=(Line("1930", credit_amount=100 * n), Line("4000", debit_amount=100 * n)),
      )
      for n in (1, 2)
    ]
    await attach_document(session, s, with_underlag)
    tx_with = await insert_transaction(
      session,
      s.company_id,
      s.user_id,
      journal_entry_id=with_underlag,
      cash_account_id=cash_account_id,
      transaction_date=date(2026, 6, 15),
      amount=-100,
      description="inbox item 1 settled",
    )
    tx_without = await insert_transaction(
      session,
      s.company_id,
      s.user_id,
      journal_entry_id=without_underlag,
      cash_account_id=cash_account_id,
      transaction_date=date(2026, 6, 15),
      amount=-200,
      description="inbox item 2 settled",
    )
    ver = await verifikat_surface(session, s.company_id)
    assert ver["ok"] is True
    assert str(without_underlag) in verifikat_ids(ver)
    assert str(with_underlag) not in verifikat_ids(ver)
    tx = await transactions_surface(session, s.company_id)
    assert tx["ok"] is True
    tx_ids = [str(t["transaction_id"]) for t in tx.get("transactions") or []]
    assert str(tx_without) in tx_ids
    assert str(tx_with) not in tx_ids

  async def test_tenant_guard_on_the_transactions_surface_null_company(self, session: AsyncSession) -> None:
    await matrix(session)
    res = await transactions_without_documents(session, None, since=None, limit=20, offset=0)
    assert len(res.get("transactions") or []) == 0


# The DO-block body of migration 20260724090000 §4, verbatim: docs pinned to a booked transaction whose verifikat never
# received the link. Only unlinked current-version docs, only into open unlocked periods.
PINNED_BACKFILL_SQL = """
  WITH gap AS (
    SELECT t.document_id, t.journal_entry_id
    FROM transactions t
    JOIN journal_entries je ON je.id = t.journal_entry_id
    JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
    WHERE t.company_id = :c AND t.document_id IS NOT NULL
      AND je.status = 'posted'
      AND fp.is_closed = false
      AND fp.locked_at IS NULL
  )
  UPDATE document_attachments d
  SET journal_entry_id = gap.journal_entry_id
  FROM gap
  WHERE d.id = gap.document_id
    AND d.journal_entry_id IS NULL
    AND d.is_current_version = true
"""


class TestTransactionPinnedDocumentBackfill:
  async def test_propagates_unlinked_pinned_docs_never_steals_linked_docs_skips_closed_periods(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    async def mk(n: int) -> UUID:
      return await insert_posted_journal_entry(
        session, s, voucher_number=n, entry_date=date(2026, 6, 15), description=f"backfill {n}", source_type="supplier_invoice_paid", lines=lines_of(100 * n)
      )

    async def pin(document_id: UUID, transaction_id: UUID) -> None:
      await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": document_id, "t": transaction_id})

    # Case A: doc pinned to the tx, never propagated.
    je_a = await mk(1)
    doc_a = await attach_document(session, s, None)
    await pin(doc_a, await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=je_a, amount=100, transaction_date=date(2026, 6, 15)))
    # Case B: the pinned doc already serves ANOTHER verifikat: it must not move.
    je_b = await mk(2)
    je_b_other = await mk(3)
    doc_b = await attach_document(session, s, je_b_other)
    await pin(doc_b, await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=je_b, amount=200, transaction_date=date(2026, 6, 16)))

    await session.execute(text(PINNED_BACKFILL_SQL), {"c": s.company_id})
    assert await anchor_of(session, doc_a) == je_a
    assert await anchor_of(session, doc_b) == je_b_other
    # Case A no longer surfaces as missing underlag.
    assert str(je_a) not in verifikat_ids(await verifikat_surface(session, s.company_id))

    # Case C: closed period (closed after the entries exist): the gap row is filtered out, the doc stays unlinked.
    je_c = await mk(4)
    doc_c = await attach_document(session, s, None)
    await pin(doc_c, await insert_transaction(session, s.company_id, s.user_id, journal_entry_id=je_c, amount=400, transaction_date=date(2026, 6, 17)))
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    await session.execute(text(PINNED_BACKFILL_SQL), {"c": s.company_id})
    assert await anchor_of(session, doc_c) is None


# The DO-block body of migration 20260727180000, verbatim: re-anchor a supplier invoice's retained document when it is
# floating although the invoice still has a posted verifikat to hang on. Registration booking first, then payment
# booking, then partial payments.
FLOATING_BACKFILL_SQL = """
  WITH candidate AS (
    SELECT
      si.document_id,
      si.company_id,
      je.id AS journal_entry_id,
      ROW_NUMBER() OVER (
        PARTITION BY si.document_id
        ORDER BY rank_source, coalesce(sip.payment_date, je.entry_date), je.id
      ) AS pick
    FROM supplier_invoices si
    JOIN document_attachments d
      ON d.id = si.document_id
     AND d.company_id = si.company_id
     AND d.journal_entry_id IS NULL
     AND d.is_current_version = true
    CROSS JOIN LATERAL (
      SELECT si.registration_journal_entry_id AS entry_id, 1 AS rank_source, NULL::uuid AS payment_id
      UNION ALL
      SELECT si.payment_journal_entry_id, 2, NULL::uuid
      UNION ALL
      SELECT p.journal_entry_id, 3, p.id
      FROM supplier_invoice_payments p
      WHERE p.supplier_invoice_id = si.id
        AND p.company_id = si.company_id
        AND p.journal_entry_id IS NOT NULL
    ) AS src(entry_id, rank_source, payment_id)
    LEFT JOIN supplier_invoice_payments sip ON sip.id = src.payment_id
    JOIN journal_entries je
      ON je.id = src.entry_id
     AND je.company_id = si.company_id
     AND je.status = 'posted'
    JOIN fiscal_periods fp
      ON fp.id = je.fiscal_period_id
     AND fp.is_closed = false
     AND fp.locked_at IS NULL
  )
  UPDATE document_attachments d
  SET journal_entry_id = candidate.journal_entry_id
  FROM candidate
  WHERE candidate.company_id = :c AND candidate.pick = 1
    AND d.id = candidate.document_id
    AND d.company_id = candidate.company_id
    AND d.journal_entry_id IS NULL
    AND d.is_current_version = true
"""


class TestFloatingSupplierInvoiceDocumentBackfill:
  async def _posted(self, session: AsyncSession, s: Seeded, n: int, source_type: str, description: str) -> UUID:
    return await insert_posted_journal_entry(
      session, s, voucher_number=n, entry_date=date(2026, 6, 15), description=f"{description} {n}", source_type=source_type, lines=lines_of(100 * n)
    )

  async def test_anchors_a_floating_doc_to_the_payment_verifikat_when_registration_was_reversed(self, session: AsyncSession) -> None:
    """The reported shape: the invoice PDF was orphaned when the rättelse it had been relinked onto was deleted, leaving
    the posted payment verifikat flagged while the verifikat view still displayed the PDF."""
    s = await seed_company(session)
    # Accounted's fixture inserted the registration directly as 'reversed'; posted -> reversed is the transition the
    # immutability trigger permits, which reaches the same row.
    je_reg = await self._posted(session, s, 1, "supplier_invoice_registered", "anchor")
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": je_reg})
    await commit_checks(session)
    je_pay = await self._posted(session, s, 2, "supplier_invoice_paid", "anchor")
    supplier_id = await insert_supplier(session, s)
    doc = await attach_document(session, s, None)
    await insert_supplier_invoice(session, s, supplier_id, 1, registration_journal_entry_id=je_reg, payment_journal_entry_id=je_pay, document_id=doc)

    assert str(je_pay) in verifikat_ids(await verifikat_surface(session, s.company_id))
    await session.execute(text(FLOATING_BACKFILL_SQL), {"c": s.company_id})
    assert await anchor_of(session, doc) == je_pay
    assert str(je_pay) not in verifikat_ids(await verifikat_surface(session, s.company_id))

  async def test_prefers_the_registration_verifikat_and_never_steals_an_anchored_doc(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je_reg = await self._posted(session, s, 1, "supplier_invoice_registered", "prefer")
    je_pay = await self._posted(session, s, 2, "supplier_invoice_paid", "prefer")
    je_other = await self._posted(session, s, 3, "manual", "prefer")
    supplier_id = await insert_supplier(session, s)
    floating = await attach_document(session, s, None)
    await insert_supplier_invoice(session, s, supplier_id, 1, registration_journal_entry_id=je_reg, payment_journal_entry_id=je_pay, document_id=floating)
    # Already serving another verifikat: it must stay put (BFL 5 kap 6 §).
    anchored = await attach_document(session, s, je_other)
    await insert_supplier_invoice(session, s, supplier_id, 2, payment_journal_entry_id=je_pay, document_id=anchored)

    await session.execute(text(FLOATING_BACKFILL_SQL), {"c": s.company_id})
    assert await anchor_of(session, floating) == je_reg
    assert await anchor_of(session, anchored) == je_other

  async def test_skips_closed_periods_the_period_lock_trigger_would_reject_the_write_anyway(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = await self._posted(session, s, 1, "supplier_invoice_paid", "closed period")
    supplier_id = await insert_supplier(session, s)
    doc = await attach_document(session, s, None)
    await insert_supplier_invoice(session, s, supplier_id, 1, payment_journal_entry_id=je, document_id=doc)
    # Closed after the fixtures exist: inserting into a closed period is itself blocked by enforce_period_lock.
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})

    await session.execute(text(FLOATING_BACKFILL_SQL), {"c": s.company_id})
    assert await anchor_of(session, doc) is None


class TestTransactionsWithoutDocumentsBankAccount:
  async def test_returns_cash_account_id_and_the_cash_account_ledger_null_when_unbackfilled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash_account_id = await insert_cash_account(session, s.company_id, "1940")
    entries = [
      await surface_entry(
        session,
        s,
        voucher_number=n,
        entry_date=date(2026, 6, n),
        description=f"bank {n}",
        source_type="bank_transaction",
        lines=lines_of(100, "1940"),
        cash_account_id=cash_account_id if n == 1 else None,
      )
      for n in (1, 2)
    ]
    tx_with, tx_without = [str(await scalar(session, "SELECT source_id FROM journal_entries WHERE id = :id", id=e)) for e in entries]

    res = await transactions_without_documents(session, s.company_id, since=None, limit=100, offset=0)
    by_id = {str(t["id"]): t for t in res["transactions"]}
    assert (str(by_id[tx_with]["cash_account_id"]), by_id[tx_with]["cash_account_ledger"]) == (str(cash_account_id), "1940")
    assert (by_id[tx_without]["cash_account_id"], by_id[tx_without]["cash_account_ledger"]) == (None, None)
