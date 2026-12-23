"""The reconcile_collection_forwards cases of tests/pg/collection-bank-sweep.pg.test.ts, against
api.invoices.collection_reconcile. The suite's other cases (the sweep hits, the Att göra reasons, the obligation count
and the sandbox teardown) stay with banking's row for the file. The withdrawn credit note case is Fortknox's own: that
branch of the RPC has no case upstream."""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from api.invoices.collection_reconcile import reconcile_collection_forwards
from api.tests.integrity.test_pg_collection_payment_forwards import case_world, forwards, insert_invoice, insert_payment, run, subset
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOTHING = {"created_payments": 0, "created_credits": 0, "reverted": 0, "skipped": 0}


async def register(session: AsyncSession, case_id: UUID) -> None:
  await run(
    session,
    "UPDATE collection_cases SET submission_status = 'registered', provider_case_ref = :ref WHERE id = :id",
    id=case_id,
    ref=f"ref-{uuid4()}",
  )


async def close_as_paid(session: AsyncSession, case_id: UUID, days_ago: int) -> None:
  await run(
    session,
    """
    UPDATE collection_cases
       SET is_open = false, stage = 'closed_paid', close_reason = 'paid', closed_at = now() - CAST(:ago AS interval)
     WHERE id = :id
    """,
    id=case_id,
    ago=timedelta(days=days_ago),
  )


class TestReconcileCollectionForwards:
  async def test_reports_a_payment_written_while_the_handover_was_in_flight(self, session: AsyncSession) -> None:
    w = await case_world(session, status="preparing")
    raced = await insert_payment(session, w, w.invoice_id, 300)
    assert await forwards(session, w.case_id) == []
    await register(session, w.case_id)
    assert await reconcile_collection_forwards(session, w.company_id) == {**NOTHING, "created_payments": 1}
    [row] = await forwards(session, w.case_id)
    subset(row, kind="payment", status="pending", amount="300.00", invoice_payment_id=raced)
    assert await reconcile_collection_forwards(session, w.company_id) == NOTHING

  async def test_never_reports_a_payment_from_before_the_handover_nor_the_providers_own_collection(self, session: AsyncSession) -> None:
    w = await case_world(session, status="preparing")
    before = await insert_payment(session, w, w.invoice_id, 200)
    await run(session, "UPDATE invoice_payments SET created_at = now() - interval '1 hour' WHERE id = :id", id=before)
    await insert_payment(session, w, w.invoice_id, 100, source="collections")
    await register(session, w.case_id)
    assert (await reconcile_collection_forwards(session, w.company_id))["created_payments"] == 0
    assert await forwards(session, w.case_id) == []

  async def test_queues_an_issued_credit_note_on_an_open_case_not_a_draft(self, session: AsyncSession) -> None:
    w = await case_world(session, status="preparing")
    credit = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-200, subtotal=-160, vat_amount=-40, status="sent")
    await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-50, subtotal=-40, vat_amount=-10, status="draft")
    await register(session, w.case_id)
    assert (await reconcile_collection_forwards(session, w.company_id))["created_credits"] == 1
    [row] = await forwards(session, w.case_id)
    subset(row, kind="credit_note", status="pending", amount="200.00", credit_invoice_id=credit)

  async def test_reverts_a_reported_payment_whose_row_is_gone_and_skips_one_never_sent(self, session: AsyncSession) -> None:
    w = await case_world(session)
    gone_reported, gone_unsent = uuid4(), uuid4()
    await run(
      session,
      """
      INSERT INTO collection_payment_forwards
        (company_id, case_id, kind, invoice_payment_id, amount, payment_date, status, forwarded_at, sent_amount)
      VALUES (:c, :case, 'payment', :reported, 100, '2026-07-01', 'forwarded', now(), 100),
             (:c, :case, 'payment', :unsent, 50, '2026-07-01', 'pending', NULL, NULL)
      """,
      c=w.company_id,
      case=w.case_id,
      reported=gone_reported,
      unsent=gone_unsent,
    )
    assert await reconcile_collection_forwards(session) == {**NOTHING, "reverted": 1, "skipped": 1}
    rows = {r["invoice_payment_id"]: r for r in await forwards(session, w.case_id)}
    subset(rows[gone_reported], status="revert_pending")
    subset(rows[gone_unsent], status="skipped", last_error="payment_removed")

  async def test_skips_an_unsent_credit_note_that_is_no_longer_issued(self, session: AsyncSession) -> None:
    w = await case_world(session)
    draft = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-50, subtotal=-40, vat_amount=-10, status="draft")
    await run(
      session,
      """
      INSERT INTO collection_payment_forwards (company_id, case_id, kind, credit_invoice_id, amount, payment_date, status)
      VALUES (:c, :case, 'credit_note', :credit, 50, '2026-07-01', 'pending')
      """,
      c=w.company_id,
      case=w.case_id,
      credit=draft,
    )
    assert await reconcile_collection_forwards(session, w.company_id) == {**NOTHING, "skipped": 1}
    [row] = await forwards(session, w.case_id)
    subset(row, status="skipped", last_error="credit_note_withdrawn")

  async def test_reaches_a_case_closed_as_paid_in_the_last_90_days_and_only_the_named_company(self, session: AsyncSession) -> None:
    recent = await case_world(session, status="preparing")
    await insert_payment(session, recent, recent.invoice_id, 1000)
    await register(session, recent.case_id)
    await close_as_paid(session, recent.case_id, 10)
    old = await case_world(session, status="preparing")
    await insert_payment(session, old, old.invoice_id, 1000)
    await register(session, old.case_id)
    await close_as_paid(session, old.case_id, 100)

    assert (await reconcile_collection_forwards(session, old.company_id))["created_payments"] == 0
    assert (await reconcile_collection_forwards(session, recent.company_id))["created_payments"] == 1
    assert len(await forwards(session, recent.case_id)) == 1
    assert (await reconcile_collection_forwards(session))["created_payments"] == 0
    assert await forwards(session, old.case_id) == []
