"""Port of src/lib/invoices/__tests__/rot-rut-reclaim-reversal.test.ts (3): sync_rot_rut_reclaim_after_reversal over real
begäran, item and invoice rows, the revert_rot_rut_reclaim_invoice RPC run for real (the TS queued its answers)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import rot_rut_reclaim_reversal
from api.invoices.rot_rut_reclaim_reversal import sync_rot_rut_reclaim_after_reversal
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Recorder:
  def __init__(self, fail: bool = False) -> None:
    self.calls: list[tuple[str, str, str]] = []
    self.fail = fail

  def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
    real = rot_rut_reclaim_reversal.revert_rot_rut_reclaim_invoice

    async def revert(session: AsyncSession, item_id: Any, invoice_id: Any, company_id: Any) -> dict[str, Any]:
      self.calls.append((str(item_id), str(invoice_id), str(company_id)))
      if self.fail:
        await session.execute(text("SELECT 1/0"))  # a database error inside the leg (the TS's 'deadlock detected')
      return await real(session, item_id, invoice_id, company_id)

    monkeypatch.setattr(rot_rut_reclaim_reversal, "revert_rot_rut_reclaim_invoice", revert)


async def reclaimed_invoice(session: AsyncSession, company: UUID, user: User, reclaimed: int) -> UUID:
  """A paid ROT invoice (12 500 total, 2 500 deduction, the customer's 10 000 paid) reopened for `reclaimed` by a
  reclaim."""
  return await insert_invoice(
    session,
    company,
    user.id,
    status="partially_paid",
    invoice_number=f"F-{uuid4().hex[:6]}",
    deduction_total=Decimal(2500),
    deduction_reclaimed_total=Decimal(reclaimed),
    paid_amount=Decimal(10000),
    remaining_amount=Decimal(reclaimed),
    due_date=date(2026, 5, 31),
  )


async def add_item(session: AsyncSession, invoice_id: UUID, reclaimed: int | None) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount, reclaimed_amount)
        VALUES (:r, :i, 2500, 0, :rc) RETURNING id
      """),
      {"r": REQUEST_ID, "i": invoice_id, "rc": reclaimed},
    )
  ).scalar_one()


async def reclaim_request(session: AsyncSession, company: UUID, user: User) -> UUID:
  voucher = uuid4()
  async with replica(session):
    await insert_request(
      session, company, user, status="rejected", requested_total=5000, decided_total=0, reclaim_journal_entry_id=voucher, reclaimed_at=date(2026, 8, 21)
    )
  return voucher


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> tuple[str, float, float]:
  row = (await session.execute(text("SELECT status, remaining_amount, deduction_reclaimed_total FROM invoices WHERE id = :i"), {"i": invoice_id})).one()
  return row.status, float(row.remaining_amount), float(row.deduction_reclaimed_total)


class TestSyncRotRutReclaimAfterReversal:
  async def test_does_nothing_when_the_reversed_voucher_is_not_a_reclaim_of_any_begaran(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    recorder = Recorder()
    recorder.install(monkeypatch)
    voucher = await reclaim_request(session, company, user)
    await sync_rot_rut_reclaim_after_reversal(session, company, uuid4())
    assert recorder.calls == []
    assert (await request_row(session))["reclaim_journal_entry_id"] == voucher

  async def test_reverts_every_marked_leg_then_frees_the_begaran(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    recorder = Recorder()
    recorder.install(monkeypatch)
    voucher = await reclaim_request(session, company, user)
    invoice_a = await reclaimed_invoice(session, company, user, 2500)
    invoice_b = await reclaimed_invoice(session, company, user, 0)
    item_a = await add_item(session, invoice_a, 2500)
    await add_item(session, invoice_b, None)  # never applied: skipped

    await sync_rot_rut_reclaim_after_reversal(session, company, voucher)

    assert recorder.calls == [(str(item_a), str(invoice_a), str(company))]
    # The customer's share is paid again: the invoice reads paid, nothing reclaimed.
    assert await invoice_state(session, invoice_a) == ("paid", 0, 0)
    marker = (await session.execute(text("SELECT reclaimed_amount FROM rot_rut_payout_request_items WHERE id = :i"), {"i": item_a})).scalar()
    assert marker is None
    request = await request_row(session)
    assert (request["reclaim_journal_entry_id"], request["reclaimed_at"]) == (None, None)

  async def test_keeps_the_request_link_when_a_leg_fails_so_a_re_run_can_finish(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    recorder = Recorder(fail=True)
    recorder.install(monkeypatch)
    voucher = await reclaim_request(session, company, user)
    invoice_a = await reclaimed_invoice(session, company, user, 2500)
    invoice_b = await reclaimed_invoice(session, company, user, 1000)
    await add_item(session, invoice_a, 2500)
    await add_item(session, invoice_b, 1000)

    await sync_rot_rut_reclaim_after_reversal(session, company, voucher)

    assert len(recorder.calls) == 1
    assert (await request_row(session))["reclaim_journal_entry_id"] == voucher
    # The failed leg rolled back to its savepoint; the session stays usable.
    assert await invoice_state(session, invoice_a) == ("partially_paid", 2500, 2500)

    # The re-run finishes the job.
    recorder.fail = False
    await sync_rot_rut_reclaim_after_reversal(session, company, voucher)
    assert await invoice_state(session, invoice_a) == ("paid", 0, 0)
    assert await invoice_state(session, invoice_b) == ("paid", 0, 0)
    assert (await request_row(session))["reclaim_journal_entry_id"] is None
