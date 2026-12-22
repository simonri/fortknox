"""Port of src/lib/core/documents/__tests__/supplier-invoice-underlag.test.ts (19 cases) against
api.bookkeeping.supplier_invoice_underlag, on real rows.

The TS queued one mocked result per `.from()` call and counted calls to show where the function stopped. Here the
invoice, its retained document, its verifikat and their periods exist for real; "stopped before the UPDATE" becomes
"the document is still floating". A failure the database cannot produce on demand (a read error, a concurrent writer)
is injected by wrapping the session's execute for the one statement.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import supplier_invoice_underlag as underlag
from api.tests.bookkeeping.conftest import insert_period
from api.tests.fixtures.pg import Seeded, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


async def invoice(session: AsyncSession, s: Seeded, *, document_id: UUID | None, registration: UUID | None = None, payment: UUID | None = None) -> str:
  supplier = await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev AB') RETURNING id", u=s.user_id, c=s.company_id)
  arrival = await scalar(session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
  invoice_id = await scalar(
    session,
    """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, total,
                                     vat_amount, currency, paid_amount, remaining_amount, document_id, registration_journal_entry_id,
                                     payment_journal_entry_id)
      VALUES (:u, :c, :sup, :a, :n, DATE '2026-06-01', DATE '2026-06-30', 'registered', 1000, 0, 'SEK', 0, 1000, :doc, :reg, :pay)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    sup=supplier,
    a=arrival,
    n=f"L-{arrival}",
    doc=document_id,
    reg=registration,
    pay=payment,
  )
  return str(invoice_id)


async def partial_payment(session: AsyncSession, s: Seeded, invoice_id: str, entry_id: UUID, payment_date: str) -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:u, :c, CAST(:i AS uuid), :d, 100, :je)
    """),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": date.fromisoformat(payment_date), "je": entry_id},
  )


async def anchored_to(session: AsyncSession, document_id: UUID) -> str | None:
  return await scalar(session, "SELECT journal_entry_id::text FROM document_attachments WHERE id = :id", id=document_id)


def intercept(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, fragment: str, action: Callable[[], Any]) -> None:
  """Run `action` (sync or async) instead of / before the first statement whose SQL contains `fragment`."""
  original = session.execute
  fired: list[int] = []

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if not fired and fragment in str(statement):
      fired.append(1)
      result = action()
      if hasattr(result, "__await__"):
        await result
    return await original(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


class ReadFailed(Exception):
  pass


def fail_with(message: str) -> Callable[[], Any]:
  def raise_() -> Any:
    raise ReadFailed(message)

  return raise_


class TestAnchorSupplierInvoiceDocument:
  async def test_anchors_a_floating_document_to_the_payment_verifikat_when_registration_was_reversed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_draft_journal_entry(session, s)  # not posted: no longer a verifikat the underlag can hang on
    payment = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration, payment=payment)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) == str(payment)
    assert await anchored_to(session, doc) == str(payment)

  async def test_prefers_the_registration_verifikat_it_is_the_primary_booking(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    payment = await insert_posted_journal_entry(session, s, voucher_number=2)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration, payment=payment)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) == str(registration)

  async def test_falls_back_to_a_partial_payment_verifikat_oldest_first(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    p1 = await insert_posted_journal_entry(session, s, voucher_number=1)
    p2 = await insert_posted_journal_entry(session, s, voucher_number=2)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc)
    await partial_payment(session, s, si, p2, "2026-06-20")
    await partial_payment(session, s, si, p1, "2026-06-10")
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) == str(p1)

  async def test_never_moves_a_document_that_is_already_anchored(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    payment = await insert_posted_journal_entry(session, s, voucher_number=2)
    doc = await insert_document(session, s, registration)
    si = await invoice(session, s, document_id=doc, registration=registration, payment=payment)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None
    assert await anchored_to(session, doc) == str(registration)

  async def test_leaves_a_superseded_document_alone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": doc})
    si = await invoice(session, s, document_id=doc, registration=registration)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None
    assert await anchored_to(session, doc) is None

  async def test_skips_a_candidate_whose_period_is_locked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-07-01T00:00:00Z' WHERE id = :p"), {"p": s.fiscal_period_id})
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None
    assert await anchored_to(session, doc) is None

  async def test_does_nothing_when_the_invoice_has_no_retained_document(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    si = await invoice(session, s, document_id=None, registration=registration)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None

  async def test_reports_a_zero_row_update_as_none(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    payment = await insert_posted_journal_entry(session, s, voucher_number=1)
    other = await insert_posted_journal_entry(session, s, voucher_number=2)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, payment=payment)
    original = session.execute

    async def concurrent_writer() -> None:
      # Another writer anchors the document between the read and the guarded update.
      await original(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :id"), {"e": other, "id": doc})

    intercept(monkeypatch, session, "UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid)", concurrent_writer)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None
    assert await anchored_to(session, doc) == str(other)

  async def test_reads_the_lock_state_from_the_entrys_own_period(self, session: AsyncSession) -> None:
    # The TS pinned the fiscal_periods embed's FK name (fiscal_periods points back at journal_entries twice). The same
    # ambiguity in SQL: a locked period whose closing_entry_id is the candidate must not stand in for its own period.
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    await insert_period(session, s.company_id, s.user_id, "2027-01-01", "2027-12-31", locked=True, closing_entry_id=registration)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration)
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) == str(registration)

  async def test_logs_the_reason_when_the_period_lock_state_cannot_be_read_and_anchors_nothing(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration)
    intercept(monkeypatch, session, "LEFT JOIN fiscal_periods fp", fail_with("more than one relationship was found for 'journal_entries'"))
    with capture_logs() as logs:
      assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None
    assert await anchored_to(session, doc) is None
    logged = " ".join(f"{e.get('event')} {e.get('reason')}" for e in logs)
    assert "failed to resolve period lock state for supplier invoice anchoring" in logged
    assert "more than one relationship" in logged

  async def test_reports_failure_as_none_instead_of_throwing_at_the_caller(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    registration = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    si = await invoice(session, s, document_id=doc, registration=registration)
    intercept(monkeypatch, session, "UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid)", fail_with("period locked"))
    assert await underlag.anchor_supplier_invoice_document(session, s.company_id, si) is None


class TestSweepFloatingSupplierInvoiceDocuments:
  @behind_pin("files", "src/lib/core/documents/supplier-invoice-underlag.ts", "the sweep counts its failures")
  async def test_anchors_every_floating_retained_document_it_finds_across_companies(self, session: AsyncSession) -> None:
    first, second = await seed_company(session), await seed_company(session)
    je1 = await insert_posted_journal_entry(session, first, voucher_number=1)
    doc1 = await insert_document(session, first, None)
    await invoice(session, first, document_id=doc1, payment=je1)
    je2 = await insert_posted_journal_entry(session, second, voucher_number=1)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": second.fiscal_period_id})
    doc2 = await insert_document(session, second, None)
    await invoice(session, second, document_id=doc2, payment=je2)

    with capture_logs() as logs:
      result = await underlag.sweep_floating_supplier_invoice_documents(session)
    # The closed one is not a failure: nothing can take it until the period opens.
    assert result == {"candidates": 2, "anchored": 1, "failed": 0}
    assert [e for e in logs if e["log_level"] == "error"] == []
    assert await anchored_to(session, doc1) == str(je1)
    assert await anchored_to(session, doc2) is None

  @behind_pin("files", "src/lib/core/documents/supplier-invoice-underlag.ts", "the scan has no order")
  async def test_reads_the_newest_invoices_first_in_a_fixed_order(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    payment = await insert_posted_journal_entry(session, s, voucher_number=1)
    invoices = [await invoice(session, s, document_id=await insert_document(session, s, None), payment=payment) for _ in range(4)]
    oldest, *same = invoices
    for invoice_id, created in ((oldest, datetime(2026, 1, 1, tzinfo=UTC)), *((i, datetime(2026, 2, 1, tzinfo=UTC)) for i in same)):
      await session.execute(text("UPDATE supplier_invoices SET created_at = :at WHERE id = CAST(:id AS uuid)"), {"at": created, "id": invoice_id})
    swept: list[str] = []

    async def anchor(_session: Any, _company_id: Any, invoice_id: str, *_: Any) -> None:
      swept.append(invoice_id)

    monkeypatch.setattr(underlag, "anchor_supplier_invoice_document", anchor)
    await underlag.sweep_floating_supplier_invoice_documents(session)
    assert swept == [*sorted(same), oldest]
    swept.clear()
    await underlag.sweep_floating_supplier_invoice_documents(session, limit=1)
    assert swept == [min(same)]

  @behind_pin("files", "src/lib/core/documents/supplier-invoice-underlag.ts", "the sweep counts its failures")
  async def test_counts_an_anchor_write_that_failed_and_reports_the_run_as_one_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    payment = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    await invoice(session, s, document_id=doc, payment=payment)
    intercept(monkeypatch, session, "UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid)", fail_with("connection reset"))
    with capture_logs() as logs:
      result = await underlag.sweep_floating_supplier_invoice_documents(session)
    assert result == {"candidates": 1, "anchored": 0, "failed": 1}
    assert [e for e in logs if e["log_level"] == "error"] == [
      {"event": "floating-document sweep could not anchor some documents", "log_level": "error", "candidates": 1, "anchored": 0, "failed": 1}
    ]

  @behind_pin("files", "src/lib/core/documents/supplier-invoice-underlag.ts", "the sweep counts its failures")
  async def test_returns_zeros_and_touches_nothing_when_no_document_is_floating(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, entry)
    await invoice(session, s, document_id=doc, payment=entry)
    assert await underlag.sweep_floating_supplier_invoice_documents(session) == {"candidates": 0, "anchored": 0, "failed": 0}

  @behind_pin("files", "src/lib/core/documents/supplier-invoice-underlag.ts", "a failed scan reads as a clean night")
  async def test_throws_when_the_candidate_scan_fails_a_broken_scan_is_not_a_clean_night(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    intercept(monkeypatch, session, "FROM supplier_invoices si", fail_with("relation walk failed"))
    with pytest.raises(RuntimeError, match="floating-document sweep query failed: relation walk failed"):
      await underlag.sweep_floating_supplier_invoice_documents(session)


class TestReanchorOrphanedSupplierInvoiceDocuments:
  async def test_re_anchors_the_supplier_invoice_whose_document_a_deleted_voucher_orphaned(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    payment = await insert_posted_journal_entry(session, s, voucher_number=1)
    doc = await insert_document(session, s, None)
    await invoice(session, s, document_id=doc, payment=payment)
    assert await underlag.reanchor_orphaned_supplier_invoice_documents(session, s.company_id, [str(doc)]) == 1
    assert await anchored_to(session, doc) == str(payment)

  async def test_leaves_a_plain_receipt_floating_so_it_returns_to_the_unlinked_pool(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, None)
    assert await underlag.reanchor_orphaned_supplier_invoice_documents(session, s.company_id, [str(doc)]) == 0
    assert await anchored_to(session, doc) is None

  async def test_short_circuits_when_the_deleted_voucher_had_no_documents(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    intercept(monkeypatch, session, "", lambda: calls.append(1))
    assert await underlag.reanchor_orphaned_supplier_invoice_documents(session, uuid4(), []) == 0
    assert calls == []
