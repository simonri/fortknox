"""Port of tests/pg/collections-rebook.pg.test.ts: the collections rebook (migration
20261021120200_collections_rebook.sql, the orphan-cancel branch of 20261021120600).

The generic storno path stays refused at the payment row (the kept block_delete_collected_payment), with or without
a storno, and a failed settlement's row goes once its voucher is cancelled as an orphan: both run against the kept
trigger. collections_rebook_release, the one way a collected payment leaves the books, is a python_service RPC not
ported yet, so its four cases are needs_stub on api.invoices.collections_rebook.collections_rebook_release
(invoicing.api.19, rebook.ts).

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): 'is not callable by a signed-in member' (EXECUTE was
revoked from authenticated; in Fortknox the service has no route of its own).
"""

from datetime import date
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db import sanctioned
from api.invoices.collections_rebook import collections_rebook_release
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_posted_journal_entry, refused, scalar, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_voucher_numbers = count(1)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


class World:
  def __init__(self, seed: Seeded, connection_id: UUID, invoice_id: UUID, case_id: UUID) -> None:
    self.seed = seed
    self.company_id = seed.company_id
    self.user_id = seed.user_id
    self.connection_id = connection_id
    self.invoice_id = invoice_id
    self.case_id = case_id


class Booked:
  def __init__(self, ref: str, entry_id: UUID, payment_id: UUID, collected_id: UUID) -> None:
    self.ref = ref
    self.entry_id = entry_id
    self.payment_id = payment_id
    self.collected_id = collected_id


async def world(session: AsyncSession) -> World:
  seed = await seed_company(session)
  connection_id = (
    await session.execute(
      text("""
        INSERT INTO collection_connections
          (company_id, user_id, route, provider_ref, display_name, state,
           catalogue_terms_version, consented_by, consented_at, activated_at, ladder_mode)
        VALUES (:c, :u, 'connect', 'acme-inkasso', 'Acme Inkasso', 'active', 'v1', :u, now(), now(), 'off')
        RETURNING id
      """),
      {"c": seed.company_id, "u": seed.user_id},
    )
  ).scalar_one()
  invoice_id, customer_id = uuid4(), uuid4()
  await run(
    session,
    "INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')",
    id=customer_id,
    u=seed.user_id,
    c=seed.company_id,
  )
  await run(
    session,
    """INSERT INTO invoices
         (id, user_id, company_id, customer_id, invoice_date, due_date, currency, vat_treatment, vat_rate,
          subtotal, vat_amount, total, status, invoice_number)
       VALUES (:id, :u, :c, :cust, '2026-06-01', '2026-06-30', 'SEK', 'standard_25', 25, 800, 200, 1000, 'sent', :n)""",
    id=invoice_id,
    u=seed.user_id,
    c=seed.company_id,
    cust=customer_id,
    n=f"T-{str(invoice_id)[:8]}",
  )
  case_id = (
    await session.execute(
      text("""
        INSERT INTO collection_cases
          (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref,
           stage, claim_amount, outstanding_principal, bank_check)
        VALUES (:c, :i, :conn, 'handover', 'reminder', 'registered', :ref, 'reminder', 1000, 1000, '{"outcome":"pass"}'::jsonb)
        RETURNING id
      """),
      {"c": seed.company_id, "i": invoice_id, "conn": connection_id, "ref": f"ref-{uuid4()}"},
    )
  ).scalar_one()
  return World(seed, connection_id, invoice_id, case_id)


async def booked_payment(session: AsyncSession, w: World) -> Booked:
  """A booked collected payment: its C voucher (Dr 1689 / Cr 1510) and its collections payment row."""
  ref = f"pay-{uuid4()}"
  entry_id = await insert_posted_journal_entry(
    session,
    w.seed,
    voucher_number=next(_voucher_numbers),
    entry_date=date(2026, 7, 2),
    source_type="invoice_paid",
    source_id=w.invoice_id,
    lines=[Line("1689", debit_amount=1000), Line("1510", credit_amount=1000)],
  )
  payment_id = (
    await session.execute(
      text("""
        INSERT INTO invoice_payments
          (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref, journal_entry_id)
        VALUES (:u, :c, :i, '2026-07-02', 1000, 'SEK', 'collections', :ref, :e)
        RETURNING id
      """),
      {"u": w.user_id, "c": w.company_id, "i": w.invoice_id, "ref": ref, "e": entry_id},
    )
  ).scalar_one()
  collected_id = (
    await session.execute(
      text("""
        INSERT INTO collection_collected_payments
          (company_id, case_id, invoice_id, provider_payment_ref, paid_at, total, capital_paid, to_agency,
           status, booked_at, invoice_payment_id, journal_entry_id)
        VALUES (:c, :case, :i, :ref, '2026-07-02', 1100, 1000, 100, 'booked', now(), :p, :e)
        RETURNING id
      """),
      {"c": w.company_id, "case": w.case_id, "i": w.invoice_id, "ref": ref, "p": payment_id, "e": entry_id},
    )
  ).scalar_one()
  return Booked(ref, entry_id, payment_id, collected_id)


async def storno(session: AsyncSession, w: World, original_id: UUID, *, storno_status: str = "posted") -> UUID:
  """What reverse_entry writes: a balanced storno with reverses_id, posted (or left a draft), then the original
  flipped to reversed. The TS's own transaction for the storno is a savepoint here, with the deferred balance checks
  run where its COMMIT ran them."""
  storno_id = uuid4()
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO journal_entries
          (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
           entry_date, description, source_type, status, reverses_id)
        VALUES (:id, :u, :c, :fp, :n, 'A', '2026-07-02', 'Makulering: inbetalning', 'storno', 'draft', :orig)
      """),
      {"id": storno_id, "u": w.user_id, "c": w.company_id, "fp": w.seed.fiscal_period_id, "n": 9000 + next(_voucher_numbers), "orig": original_id},
    )
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        SELECT :id, account_number, credit_amount, debit_amount FROM journal_entry_lines WHERE journal_entry_id = :orig
      """),
      {"id": storno_id, "orig": original_id},
    )
    if storno_status == "posted":
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": storno_id})
    await commit_checks(session)
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id", id=original_id, s=storno_id)
  return storno_id


async def collected(session: AsyncSession, collected_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""
        SELECT status, invoice_payment_id, journal_entry_id, payment_record_document_id, booked_at, booked_by,
               booking_lease_until, rebooked_entry_ids
          FROM collection_collected_payments WHERE id = :id
      """),
        {"id": collected_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def payment_exists(session: AsyncSession, payment_id: UUID) -> bool:
  return await scalar(session, "SELECT count(*) FROM invoice_payments WHERE id = :id", id=payment_id) == 1


async def remove_payment(session: AsyncSession, payment_id: UUID) -> None:
  await session.execute(text("DELETE FROM invoice_payments WHERE id = :id"), {"id": payment_id})


async def release(session: AsyncSession, company_id: UUID, collected_id: UUID) -> Any:
  async with session.begin_nested():
    return await collections_rebook_release(session, company_id, collected_id)


class TestGenericStornoStaysRefused:
  async def test_refuses_to_delete_the_collections_payment_row_before_and_after_a_storno_of_its_voucher(self, session: AsyncSession) -> None:
    w = await world(session)
    p = await booked_payment(session, w)
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await remove_payment(session, p.payment_id)
    # The generic storno's payment sync deletes the row after the voucher is reversed: still refused.
    await storno(session, w, p.entry_id)
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await remove_payment(session, p.payment_id)
    assert await payment_exists(session, p.payment_id)

  async def test_lets_a_failed_settlement_remove_its_row_once_the_voucher_is_cancelled_as_an_orphan(self, session: AsyncSession) -> None:
    """Migration 20261021120600."""
    w = await world(session)
    p = await booked_payment(session, w)
    # The settlement lost its race before the collected payment was booked.
    await run(
      session,
      """UPDATE collection_collected_payments
            SET status = 'needs_review', review_reason = 'INVOICE_PAID_RACE', booked_at = NULL, invoice_payment_id = NULL, journal_entry_id = NULL
          WHERE id = :id""",
      id=p.collected_id,
    )
    # Still posted: refused.
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await remove_payment(session, p.payment_id)
    # What cancel_orphaned_entry writes for the fresh orphan voucher.
    async with sanctioned(session, "gnubok.allow_posted_cancel"):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": p.entry_id})
    await remove_payment(session, p.payment_id)
    assert not await payment_exists(session, p.payment_id)


class TestCollectionsRebookRelease:
  @pytest.mark.needs_stub("api.invoices.collections_rebook.collections_rebook_release")
  async def test_deletes_the_payment_row_of_a_reversed_c_voucher_and_puts_the_payment_back_to_pending(self, session: AsyncSession) -> None:
    w = await world(session)
    p = await booked_payment(session, w)
    storno_id = await storno(session, w, p.entry_id)
    result = await release(session, w.company_id, p.collected_id)
    assert result == {"reversed_entry_id": p.entry_id, "storno_entry_id": storno_id, "invoice_id": w.invoice_id}
    assert not await payment_exists(session, p.payment_id)
    assert await collected(session, p.collected_id) == {
      "status": "pending",
      "invoice_payment_id": None,
      "journal_entry_id": None,
      "payment_record_document_id": None,
      "booked_at": None,
      "booked_by": None,
      "booking_lease_until": None,
      "rebooked_entry_ids": [p.entry_id],
    }
    # Once released there is nothing left to release.
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_NOT_BOOKED"):
      await release(session, w.company_id, p.collected_id)

  @pytest.mark.needs_stub("api.invoices.collections_rebook.collections_rebook_release")
  async def test_closes_the_window_again_inside_the_same_transaction(self, session: AsyncSession) -> None:
    w = await world(session)
    p = await booked_payment(session, w)
    other = await booked_payment(session, w)
    await storno(session, w, p.entry_id)
    with pytest.raises(Exception, match="COLLECTED_PAYMENT_DELETE_BLOCKED"):
      async with session.begin_nested():
        await collections_rebook_release(session, w.company_id, p.collected_id)
        await remove_payment(session, other.payment_id)
    # The whole transaction rolled back: the released payment is booked again.
    assert await payment_exists(session, p.payment_id)
    row = await collected(session, p.collected_id)
    assert (row["status"], row["journal_entry_id"]) == ("booked", p.entry_id)

  @pytest.mark.needs_stub("api.invoices.collections_rebook.collections_rebook_release")
  async def test_refuses_a_voucher_that_no_posted_storno_reversed(self, session: AsyncSession) -> None:
    w = await world(session)
    posted = await booked_payment(session, w)
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_NOT_REVERSED"):
      await release(session, w.company_id, posted.collected_id)
    draft = await booked_payment(session, w)
    await storno(session, w, draft.entry_id, storno_status="draft")
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_NOT_REVERSED"):
      await release(session, w.company_id, draft.collected_id)
    assert await payment_exists(session, posted.payment_id)
    assert await payment_exists(session, draft.payment_id)

  @pytest.mark.needs_stub("api.invoices.collections_rebook.collections_rebook_release")
  async def test_refuses_another_company_a_payment_not_booked_a_payment_a_payout_settled_and_a_payment_row_that_is_not_the_vouchers(
    self, session: AsyncSession
  ) -> None:
    w = await world(session)
    other = await world(session)
    p = await booked_payment(session, w)
    await storno(session, w, p.entry_id)
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_NOT_FOUND"):
      await release(session, other.company_id, p.collected_id)

    pending = (
      await session.execute(
        text("""
          INSERT INTO collection_collected_payments (company_id, case_id, invoice_id, provider_payment_ref, paid_at, capital_paid)
          VALUES (:c, :case, :i, :ref, '2026-07-02', 500) RETURNING id
        """),
        {"c": w.company_id, "case": w.case_id, "i": w.invoice_id, "ref": f"pay-{uuid4()}"},
      )
    ).scalar_one()
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_NOT_BOOKED"):
      await release(session, w.company_id, pending)

    settlement_id = (
      await session.execute(
        text("""
          INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok)
          VALUES (:c, :conn, :ref, '2026-07-05', 875, 'SEK', true) RETURNING id
        """),
        {"c": w.company_id, "conn": w.connection_id, "ref": f"stl-{uuid4()}"},
      )
    ).scalar_one()
    await run(session, "UPDATE collection_collected_payments SET settlement_id = :s WHERE id = :id", id=p.collected_id, s=settlement_id)
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_SETTLED"):
      await release(session, w.company_id, p.collected_id)
    await run(session, "UPDATE collection_collected_payments SET settlement_id = NULL WHERE id = :id", id=p.collected_id)

    # The payment row named on the collected payment must be the collections row on its voucher.
    bank = (
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref)
          VALUES (:u, :c, :i, '2026-07-02', 1000, 'SEK', 'bank', :ref) RETURNING id
        """),
        {"u": w.user_id, "c": w.company_id, "i": w.invoice_id, "ref": p.ref},
      )
    ).scalar_one()
    await run(session, "UPDATE collection_collected_payments SET invoice_payment_id = :b WHERE id = :id", id=p.collected_id, b=bank)
    with pytest.raises(Exception, match="COLLECTIONS_REBOOK_PAYMENT_MISMATCH"):
      await release(session, w.company_id, p.collected_id)
    assert await payment_exists(session, p.payment_id)
    assert await payment_exists(session, bank)
