"""Port of src/lib/pending-operations/__tests__/inbox-link-status.pg.test.ts.

The "from inbox" commit handlers (lib/pending-operations/commit.ts commitCreateVoucher and
commitCreateSupplierInvoiceFromInbox) resolve the source inbox row by stamping a link column only. An earlier version
also wrote status='confirmed' in the same UPDATE, which invoice_inbox_items_status_check (received | error) rejects,
so the whole statement failed and the link never landed. These cases pin the database contract the fix relies on.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STATUS_CHECK = "invoice_inbox_items_status_check|violates check constraint"


async def _insert_inbox_item(session: AsyncSession, s: Seeded) -> UUID:
  """status='received', source='upload': a fresh, unresolved inbox row."""
  inbox_id = uuid4()
  await session.execute(
    text("INSERT INTO invoice_inbox_items (id, user_id, company_id, status, source) VALUES (:id, :u, :c, 'received', 'upload')"),
    {"id": inbox_id, "u": s.user_id, "c": s.company_id},
  )
  return inbox_id


async def _insert_supplier_invoice(session: AsyncSession, s: Seeded) -> UUID:
  supplier_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Test Leverantör AB')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
      VALUES (:id, :u, :c, :s, 1, 'INV-1', '2026-05-01', '2026-05-31')
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "s": supplier_id},
  )
  return invoice_id


async def _read_inbox(session: AsyncSession, inbox_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("SELECT status, created_journal_entry_id, created_supplier_invoice_id FROM invoice_inbox_items WHERE id = :id"), {"id": inbox_id}
    )
  ).one()
  return dict(row._mapping)


class TestStatusCheckRootCause:
  async def test_rejects_status_confirmed(self, session: AsyncSession) -> None:
    inbox_id = await _insert_inbox_item(session, await seed_company(session))
    async with refused(session, match=STATUS_CHECK):
      await session.execute(text("UPDATE invoice_inbox_items SET status = 'confirmed' WHERE id = :id"), {"id": inbox_id})

  async def test_accepts_the_two_legal_status_values_received_and_error(self, session: AsyncSession) -> None:
    inbox_id = await _insert_inbox_item(session, await seed_company(session))
    await session.execute(text("UPDATE invoice_inbox_items SET status = 'error' WHERE id = :id"), {"id": inbox_id})
    await session.execute(text("UPDATE invoice_inbox_items SET status = 'received' WHERE id = :id"), {"id": inbox_id})
    assert (await _read_inbox(session, inbox_id))["status"] == "received"


# The race guard of commitCreateVoucher: only the first commit on a still-unresolved row wins.
VOUCHER_WHERE = """WHERE id = :id AND company_id = :c AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL RETURNING id"""


class TestCommitCreateVoucherInboxLink:
  async def test_old_buggy_form_is_rejected_atomically_link_never_lands(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    inbox_id = await _insert_inbox_item(session, s)
    je = await insert_draft_journal_entry(session, s)
    async with refused(session, match=STATUS_CHECK):
      await session.execute(
        text(f"UPDATE invoice_inbox_items SET created_journal_entry_id = :je, status = 'confirmed' {VOUCHER_WHERE}"),
        {"je": je, "id": inbox_id, "c": s.company_id},
      )
    row = await _read_inbox(session, inbox_id)
    assert row["created_journal_entry_id"] is None
    assert row["status"] == "received"

  async def test_fixed_form_lands_created_journal_entry_id_and_leaves_status_received(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    inbox_id = await _insert_inbox_item(session, s)
    je = await insert_draft_journal_entry(session, s)
    res = await session.execute(
      text(f"UPDATE invoice_inbox_items SET created_journal_entry_id = :je {VOUCHER_WHERE}"), {"je": je, "id": inbox_id, "c": s.company_id}
    )
    assert len(res.all()) == 1
    row = await _read_inbox(session, inbox_id)
    assert row["created_journal_entry_id"] == je
    assert row["status"] == "received"

  async def test_race_guard_a_second_commit_on_an_already_linked_row_updates_0_rows(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    inbox_id = await _insert_inbox_item(session, s)
    je1 = await insert_draft_journal_entry(session, s)
    je2 = await insert_draft_journal_entry(session, s)
    stamp = text(f"UPDATE invoice_inbox_items SET created_journal_entry_id = :je {VOUCHER_WHERE}")
    assert len((await session.execute(stamp, {"je": je1, "id": inbox_id, "c": s.company_id})).all()) == 1
    assert len((await session.execute(stamp, {"je": je2, "id": inbox_id, "c": s.company_id})).all()) == 0
    assert (await _read_inbox(session, inbox_id))["created_journal_entry_id"] == je1

  async def test_two_inbox_rows_may_point_at_the_same_verifikat(self, session: AsyncSession) -> None:
    # Invoice + payment confirmation on one verifikat (migration 20260911120500 dropped the UNIQUE).
    s = await seed_company(session)
    inbox_a = await _insert_inbox_item(session, s)
    inbox_b = await _insert_inbox_item(session, s)
    je = await insert_draft_journal_entry(session, s)
    stamp = text(f"UPDATE invoice_inbox_items SET created_journal_entry_id = :je {VOUCHER_WHERE}")
    for inbox_id in (inbox_a, inbox_b):
      assert len((await session.execute(stamp, {"je": je, "id": inbox_id, "c": s.company_id})).all()) == 1
    assert (await _read_inbox(session, inbox_a))["created_journal_entry_id"] == je
    assert (await _read_inbox(session, inbox_b))["created_journal_entry_id"] == je


# commitCreateSupplierInvoiceFromInbox: id + company_id only (idempotency is an early return upstream).
SUPPLIER_WHERE = "WHERE id = :id AND company_id = :c RETURNING id"


class TestCommitCreateSupplierInvoiceFromInboxLink:
  async def test_old_buggy_form_is_rejected_atomically_link_never_lands(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    inbox_id = await _insert_inbox_item(session, s)
    invoice_id = await _insert_supplier_invoice(session, s)
    async with refused(session, match=STATUS_CHECK):
      await session.execute(
        text(f"UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si, status = 'confirmed' {SUPPLIER_WHERE}"),
        {"si": invoice_id, "id": inbox_id, "c": s.company_id},
      )
    row = await _read_inbox(session, inbox_id)
    assert row["created_supplier_invoice_id"] is None
    assert row["status"] == "received"

  async def test_fixed_form_lands_created_supplier_invoice_id_and_leaves_status_received(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    inbox_id = await _insert_inbox_item(session, s)
    invoice_id = await _insert_supplier_invoice(session, s)
    res = await session.execute(
      text(f"UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si {SUPPLIER_WHERE}"), {"si": invoice_id, "id": inbox_id, "c": s.company_id}
    )
    assert len(res.all()) == 1
    row = await _read_inbox(session, inbox_id)
    assert row["created_supplier_invoice_id"] == invoice_id
    assert row["status"] == "received"
