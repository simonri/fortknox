"""Port of tests/pg/collection-payment-forwards.pg.test.ts: payment provenance and forwarding to the collections
provider (migrations 20261012030300_invoice_payment_provenance.sql and 20261012030400_collection_payment_forwards.sql).

Run against the kept schema: invoice_payments.source, the outbox the kept triggers fill (collection_forward_* on
invoice_payments, invoices and collection_cases) from every writer, the Python ports of match_batch_allocate
(api.reconciliation.match_batch_allocate) and link_invoice_to_voucher (api.invoices.voucher_matching) included, the
guards on a payment the provider collected (block_delete_collected_payment and the source lock), the forward shape
guard, and the sandbox teardown (cleanup_sandbox_user stays SQL). Accounted's service-role statements are the
session's own with no user context; the members' read case runs under company_scope (the CompanyScoped hook, PLAN
4.2).

needs_stub: the drain and the seed are python_service RPCs not ported yet: claim_collection_forwards,
finish_collection_forward and seed_collection_forwards (api.invoices.collection_forwarding, invoicing.api.18 with
forwarding.ts), and the Att göra rows read collection_attention_case_ids (api.agent.worklist_collections, agent.api.13).
The concurrent claim runs on a scratch database (api.tests.fixtures.scratch) where transactions really overlap.

Each test runs in one transaction, where now() never moves; every forward row is stamped with clock_timestamp() as it
is written so ORDER BY created_at keeps the TS's write order.

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): the members' 'write none' half (an INSERT as
authenticated answered permission denied) and the has_table_privilege checks of that case.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent.worklist_collections import collection_attention_case_ids
from api.common.db.postgres import create_async_engine
from api.companies.scoping import company_scope
from api.invoices.collection_forwarding import claim_collection_forwards, finish_collection_forward, seed_collection_forwards
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.models.platform import CollectionPaymentForward
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company, step
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

_voucher_numbers = count(1)


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def stamp(session: AsyncSession) -> None:
  """Give the forward rows the last statement wrote a created_at of their own (see the module docstring)."""
  await session.execute(text("UPDATE collection_payment_forwards SET created_at = clock_timestamp() WHERE created_at = transaction_timestamp()"))


class World:
  def __init__(self, seed: Seeded, connection_id: UUID, invoice_id: UUID, case_id: UUID) -> None:
    self.seed = seed
    self.company_id = seed.company_id
    self.user_id = seed.user_id
    self.fiscal_period_id = seed.fiscal_period_id
    self.connection_id = connection_id
    self.invoice_id = invoice_id
    self.case_id = case_id


async def insert_connection(session: AsyncSession, seed: Seeded, route: str = "connect") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO collection_connections
          (company_id, user_id, route, provider_ref, display_name, state,
           catalogue_terms_version, consented_by, consented_at, activated_at, ladder_mode)
        VALUES (:c, :u, :route, 'acme-inkasso', 'Acme Inkasso', 'active', 'v1', :u, now(), now(), 'off')
        RETURNING id
      """),
      {"c": seed.company_id, "u": seed.user_id, "route": route},
    )
  ).scalar_one()


async def insert_customer(session: AsyncSession, seed: Seeded) -> UUID:
  customer_id = uuid4()
  await run(
    session,
    "INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')",
    id=customer_id,
    u=seed.user_id,
    c=seed.company_id,
  )
  return customer_id


async def insert_invoice(session: AsyncSession, seed: Seeded, **cols: Any) -> UUID:
  invoice_id = uuid4()
  customer_id = cols.get("customer_id") or await insert_customer(session, seed)
  status = cols.get("status", "sent")
  base: dict[str, Any] = {
    "id": invoice_id,
    "user_id": seed.user_id,
    "company_id": seed.company_id,
    "customer_id": customer_id,
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 6, 30),
    "currency": "SEK",
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "subtotal": 800,
    "vat_amount": 200,
    "total": 1000,
    "status": status,
    "invoice_number": None if status == "draft" else f"T-{str(invoice_id)[:8]}",
    **cols,
  }
  await run(session, f"INSERT INTO invoices ({', '.join(base)}) VALUES ({', '.join(f':{k}' for k in base)})", **base)
  await stamp(session)
  return invoice_id


async def insert_case(session: AsyncSession, company_id: UUID, invoice_id: UUID, connection_id: UUID, *, status: str = "registered") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO collection_cases
          (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref,
           stage, claim_amount, outstanding_principal, bank_check)
        VALUES (:c, :i, :conn, 'handover', 'reminder', :status, :ref, 'reminder', 1000, 1000, '{"outcome":"pass"}'::jsonb)
        RETURNING id
      """),
      {"c": company_id, "i": invoice_id, "conn": connection_id, "status": status, "ref": f"ref-{uuid4()}" if status == "registered" else None},
    )
  ).scalar_one()


_UNSET: Any = object()


async def insert_payment(
  session: AsyncSession,
  seed: Seeded | World,
  invoice_id: UUID,
  amount: Decimal | int | str,
  *,
  source: str | None = _UNSET,
  payment_date: date = date(2026, 7, 2),
) -> UUID:
  async with session.begin_nested():
    payment_id = (
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source)
          VALUES (:u, :c, :i, :d, :amount, 'SEK', :source) RETURNING id
        """),
        {
          "u": seed.user_id,
          "c": seed.company_id,
          "i": invoice_id,
          "d": payment_date,
          "amount": Decimal(str(amount)),
          "source": "bank" if source is _UNSET else source,
        },
      )
    ).scalar_one()
  await stamp(session)
  return payment_id


async def forwards(session: AsyncSession, case_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id, kind, status, amount::text AS amount, invoice_payment_id, credit_invoice_id, payment_date::text AS payment_date,
             last_error, sent_amount::text AS sent_amount, ignored_amount::text AS ignored_amount, forwarded_at, lease_token, next_attempt_at
        FROM collection_payment_forwards WHERE case_id = :case ORDER BY created_at, id
    """),
    {"case": case_id},
  )
  return [dict(r) for r in rows.mappings()]


async def case_world(session: AsyncSession, *, status: str = "registered") -> World:
  """A company with an active connection and a case on a 1 000 kr invoice."""
  seed = await seed_company(session)
  connection_id = await insert_connection(session, seed)
  invoice_id = await insert_invoice(session, seed)
  case_id = await insert_case(session, seed.company_id, invoice_id, connection_id, status=status)
  return World(seed, connection_id, invoice_id, case_id)


async def claim(session: AsyncSession, company_id: UUID, limit: int = 10) -> list[dict[str, Any]]:
  return [dict(row) for row in await claim_collection_forwards(session, limit, 60, company_id)]


async def finish(session: AsyncSession, row: dict[str, Any], result: Any, **extra: Any) -> str:
  return await finish_collection_forward(
    session,
    row["id"],
    row["lease_token"],
    result,
    extra.get("provider_ref"),
    None if extra.get("sent") is None else Decimal(str(extra["sent"])),
    None if extra.get("ignored") is None else Decimal(str(extra["ignored"])),
    extra.get("error"),
    extra.get("retry_at"),
  )


def subset(row: dict[str, Any], **expected: Any) -> None:
  assert {k: row[k] for k in expected} == expected


class TestInvoicePaymentsProvenance:
  async def test_stores_the_source_and_the_outside_reference_and_refuses_an_unknown_source(self, session: AsyncSession) -> None:
    w = await case_world(session)
    row = (
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, source, external_ref)
          VALUES (:u, :c, :i, '2026-07-01', 100, 'stripe', 'evt_1') RETURNING source, external_ref
        """),
        {"u": w.user_id, "c": w.company_id, "i": w.invoice_id},
      )
    ).one()
    assert (row.source, row.external_ref) == ("stripe", "evt_1")
    async with refused(session, "invoice_payments_source_check"):
      await insert_payment(session, w, w.invoice_id, 10, source="cash_box")


class TestForwardsFilledByTriggers:
  async def test_queues_every_payment_on_an_invoice_under_collection_from_any_writer_with_its_amount_and_date(self, session: AsyncSession) -> None:
    w = await case_world(session)
    payment_id = await insert_payment(session, w, w.invoice_id, "400.5", source="manual", payment_date=date(2026, 7, 3))
    legacy = await insert_payment(session, w, w.invoice_id, 100, source=None)
    rows = await forwards(session, w.case_id)
    assert len(rows) == 2
    subset(
      rows[0],
      kind="payment",
      status="pending",
      amount="400.50",
      invoice_payment_id=payment_id,
      credit_invoice_id=None,
      payment_date="2026-07-03",
    )
    # A row without a source (SQL RPCs, legacy) is not from the provider: it is reported.
    subset(rows[1], invoice_payment_id=legacy, status="pending")

  async def test_never_queues_a_payment_the_provider_collected_itself(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await insert_payment(session, w, w.invoice_id, 400, source="collections")
    assert await forwards(session, w.case_id) == []

  async def test_queues_nothing_without_a_reachable_case_none_preparing_refused_withdrawn(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    connection_id = await insert_connection(session, seed)

    plain = await insert_invoice(session, seed)
    await insert_payment(session, seed, plain, 100)

    preparing = await insert_invoice(session, seed)
    preparing_case = await insert_case(session, seed.company_id, preparing, connection_id, status="preparing")
    await insert_payment(session, seed, preparing, 100)

    withdrawn = await insert_invoice(session, seed)
    withdrawn_case = await insert_case(session, seed.company_id, withdrawn, connection_id)
    await run(
      session,
      """UPDATE collection_cases SET is_open = false, closed_at = now(), stage = 'closed_other', close_reason = 'withdrawn'
          WHERE id = :id""",
      id=withdrawn_case,
    )
    await insert_payment(session, seed, withdrawn, 100)

    assert await scalar(session, "SELECT count(*) FROM collection_payment_forwards WHERE company_id = :c", c=seed.company_id) == 0
    assert await forwards(session, preparing_case) == []

  async def test_queues_for_a_submitted_case_and_for_a_case_closed_as_paid_in_the_last_90_days(self, session: AsyncSession) -> None:
    """A submitted case's rows are sent once it is registered."""
    submitted = await case_world(session, status="submitted")
    await insert_payment(session, submitted, submitted.invoice_id, 100)
    assert len(await forwards(session, submitted.case_id)) == 1

    # The rematch race: the claim was closed as paid, a reported payment is unmatched (the revert reopens the claim)
    # and matched again.
    paid = await case_world(session)
    await run(
      session,
      "UPDATE collection_cases SET is_open = false, closed_at = now(), stage = 'closed_paid', close_reason = 'paid' WHERE id = :id",
      id=paid.case_id,
    )
    await insert_payment(session, paid, paid.invoice_id, 100)
    assert len(await forwards(session, paid.case_id)) == 1

    old = await case_world(session)
    await run(
      session,
      """UPDATE collection_cases SET is_open = false, closed_at = now() - interval '91 days', stage = 'closed_paid',
                close_reason = 'paid' WHERE id = :id""",
      id=old.case_id,
    )
    await insert_payment(session, old, old.invoice_id, 100)
    assert await forwards(session, old.case_id) == []

  async def test_queues_a_payment_written_by_match_batch_allocate(self, session: AsyncSession) -> None:
    w = await case_world(session)
    tx_id = uuid4()
    await run(
      session,
      """INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
         VALUES (:id, :u, :c, '2026-07-04', 'Inbetalning', 1000, 'SEK', 'uncategorized')""",
      id=tx_id,
      u=w.user_id,
      c=w.company_id,
    )
    async with as_user(session, w.user_id, w.company_id):
      result = await match_batch_allocate(session, tx_id, [{"kind": "customer_invoice", "invoice_id": str(w.invoice_id), "amount": 1000}], w.company_id)
      assert result["ok"] is True, result
      queued = await session.execute(
        text("""
          SELECT f.status, f.amount::text AS amount, f.payment_date::text AS payment_date
            FROM collection_payment_forwards f
            JOIN invoice_payments ip ON ip.id = f.invoice_payment_id
           WHERE f.case_id = :case AND ip.transaction_id = :tx
        """),
        {"case": w.case_id, "tx": tx_id},
      )
      assert [dict(r) for r in queued.mappings()] == [{"status": "pending", "amount": "1000.00", "payment_date": "2026-07-04"}]

  async def test_queues_a_payment_written_by_link_invoice_to_voucher(self, session: AsyncSession) -> None:
    w = await case_world(session)
    voucher_id = await insert_posted_journal_entry(
      session,
      w.seed,
      voucher_number=next(_voucher_numbers),
      entry_date=date(2026, 7, 5),
      description="Betalning",
      source_type="manual",
      lines=[Line("1930", debit_amount=1000), Line("1510", credit_amount=1000)],
    )
    async with as_user(session, w.user_id, w.company_id):
      result = await link_invoice_to_voucher_rpc(session, w.invoice_id, voucher_id, w.user_id, w.company_id, None)
      assert result["ok"] is True, result
      queued = await session.execute(text("SELECT status, amount::text AS amount FROM collection_payment_forwards WHERE case_id = :case"), {"case": w.case_id})
      assert [dict(r) for r in queued.mappings()] == [{"status": "pending", "amount": "1000.00"}]

  async def test_a_removed_payment_reported_revert_pending_not_yet_reported_skipped_a_failed_report_skipped(self, session: AsyncSession) -> None:
    w = await case_world(session)
    reported = await insert_payment(session, w, w.invoice_id, 100)
    waiting = await insert_payment(session, w, w.invoice_id, 200)
    failed_report = await insert_payment(session, w, w.invoice_id, 300)
    await run(
      session,
      "UPDATE collection_payment_forwards SET status = 'forwarded', forwarded_at = now(), sent_amount = amount WHERE invoice_payment_id = :p",
      p=reported,
    )
    await run(session, "UPDATE collection_payment_forwards SET status = 'failed' WHERE invoice_payment_id = :p", p=failed_report)

    await run(session, "DELETE FROM invoice_payments WHERE id = ANY(:ids)", ids=[reported, waiting, failed_report])
    by_payment = {r["invoice_payment_id"]: r for r in await forwards(session, w.case_id)}
    subset(by_payment[reported], status="revert_pending", last_error=None)
    subset(by_payment[waiting], status="skipped", last_error="payment_removed")
    subset(by_payment[failed_report], status="skipped")

  async def test_a_failed_submission_skips_what_waited_for_the_case(self, session: AsyncSession) -> None:
    w = await case_world(session, status="submitted")
    await insert_payment(session, w, w.invoice_id, 100)
    await run(session, "UPDATE collection_cases SET submission_status = 'failed', is_open = false, closed_at = now() WHERE id = :id", id=w.case_id)
    rows = await forwards(session, w.case_id)
    assert len(rows) == 1
    subset(rows[0], status="skipped", last_error="case_submission_failed")


class TestCreditNoteForwards:
  async def test_queues_a_credit_note_issued_against_a_case_invoice_for_the_customer_share_inserted_as_sent_or_flipped_from_draft(
    self, session: AsyncSession
  ) -> None:
    w = await case_world(session)
    inserted = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-400, subtotal=-320, vat_amount=-80, status="sent")
    draft = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-100, subtotal=-80, vat_amount=-20, status="draft")
    rows = await forwards(session, w.case_id)
    assert len(rows) == 1
    subset(rows[0], kind="credit_note", credit_invoice_id=inserted, amount="400.00", status="pending", payment_date="2026-06-01")

    await run(session, "UPDATE invoices SET status = 'sent', invoice_number = 'K-1' WHERE id = :id", id=draft)
    await stamp(session)
    rows = await forwards(session, w.case_id)
    assert [(r["credit_invoice_id"], r["amount"]) for r in rows] == [(inserted, "400.00"), (draft, "100.00")]

  async def test_withdraws_a_credit_note_whose_issue_failed_reports_it_again_when_it_is_issued_again_and_drops_a_removed_one(
    self, session: AsyncSession
  ) -> None:
    w = await case_world(session)
    note = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-100, subtotal=-80, vat_amount=-20, status="sent")
    await run(session, "UPDATE invoices SET status = 'draft' WHERE id = :id", id=note)
    rows = await forwards(session, w.case_id)
    assert len(rows) == 1
    subset(rows[0], status="skipped", last_error="credit_note_withdrawn")

    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :id", id=note)
    rows = await forwards(session, w.case_id)
    assert len(rows) == 1
    subset(rows[0], status="pending", last_error=None)

    removed = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-50, subtotal=-40, vat_amount=-10, status="sent")
    await run(session, "DELETE FROM invoices WHERE id = :id", id=removed)
    gone = next(r for r in await forwards(session, w.case_id) if r["credit_invoice_id"] == removed)
    subset(gone, status="skipped", last_error="credit_note_removed")

  async def test_queues_no_credit_note_for_an_invoice_without_an_open_case_nor_a_draft_one(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    invoice_id = await insert_invoice(session, seed)
    await insert_invoice(session, seed, credited_invoice_id=invoice_id, total=-100, subtotal=-80, vat_amount=-20, status="sent")
    assert await scalar(session, "SELECT count(*) FROM collection_payment_forwards WHERE company_id = :c", c=seed.company_id) == 0


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "payment_forwards") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_collection_payment_forwards", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


STUB_CLAIM = "api.invoices.collection_forwarding.claim_collection_forwards"


class TestClaimAndFinish:
  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_hands_out_one_row_per_case_per_claim_a_revert_first_and_waits_for_a_leased_head(self, session: AsyncSession) -> None:
    w = await case_world(session)
    first = await insert_payment(session, w, w.invoice_id, 100)
    await insert_payment(session, w, w.invoice_id, 200)
    reported = await insert_payment(session, w, w.invoice_id, 300)
    await run(
      session,
      "UPDATE collection_payment_forwards SET status = 'forwarded', forwarded_at = now(), sent_amount = amount WHERE invoice_payment_id = :p",
      p=reported,
    )
    await run(session, "DELETE FROM invoice_payments WHERE id = :id", id=reported)

    one = await claim(session, w.company_id)
    assert len(one) == 1
    subset(one[0], status="revert_pending", attempts=1)
    # The head is leased: the case waits whole.
    assert await claim(session, w.company_id) == []
    assert await finish(session, one[0], "reverted") == "reverted"

    nxt = await claim(session, w.company_id)
    assert len(nxt) == 1
    rows = await forwards(session, w.case_id)
    assert next(r for r in rows if r["id"] == nxt[0]["id"])["invoice_payment_id"] == first

  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_never_hands_one_row_to_two_concurrent_callers(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as setup:
      w = await case_world(setup)
      other = await insert_invoice(setup, w.seed)
      other_case = await insert_case(setup, w.company_id, other, w.connection_id)
      await insert_payment(setup, w, w.invoice_id, 100)
      await insert_payment(setup, w, other, 100)
      parallel = await case_world(setup)
      for i in range(6):
        invoice_id = await insert_invoice(setup, parallel.seed)
        await insert_case(setup, parallel.company_id, invoice_id, parallel.connection_id)
        await insert_payment(setup, parallel, invoice_id, 10 + i)
      await setup.commit()

    async with AsyncSession(scratch_engine) as a, AsyncSession(scratch_engine) as b:
      held = await claim(a, w.company_id)
      assert len(held) == 2
      # The first caller's transaction still holds the rows: the second skips them.
      assert await claim(b, w.company_id) == []
      await b.commit()
      await a.commit()

    async with AsyncSession(scratch_engine) as c:
      # Committed leases keep them out too.
      assert await claim(c, w.company_id) == []
      assert (await forwards(c, other_case))[0]["lease_token"] is not None
      await c.rollback()

    async with AsyncSession(scratch_engine) as x_session, AsyncSession(scratch_engine) as y_session:
      x, y = await asyncio.gather(claim(x_session, parallel.company_id, 4), claim(y_session, parallel.company_id, 4))
      await x_session.commit()
      await y_session.commit()
    ids = [r["id"] for r in [*x, *y]]
    assert len(set(ids)) == len(ids)

  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_waits_for_a_resting_row_and_for_a_case_that_is_not_registered_yet(self, session: AsyncSession) -> None:
    w = await case_world(session, status="submitted")
    await insert_payment(session, w, w.invoice_id, 100)
    assert await claim(session, w.company_id) == []
    await run(
      session, "UPDATE collection_cases SET submission_status = 'registered', provider_case_ref = :ref WHERE id = :id", id=w.case_id, ref=f"ref-{uuid4()}"
    )
    [row] = await claim(session, w.company_id)
    retry_at = datetime.now(UTC) + timedelta(hours=1)
    assert await finish(session, row, "retry", error="CONNECTOR_TIMEOUT", retry_at=retry_at) == "pending"
    assert await claim(session, w.company_id) == []
    subset((await forwards(session, w.case_id))[0], status="pending", last_error="CONNECTOR_TIMEOUT", lease_token=None)

  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_finishes_only_with_the_lease_token_and_records_what_the_provider_holds(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await insert_payment(session, w, w.invoice_id, 500)
    [row] = await claim(session, w.company_id)
    assert await finish(session, {"id": row["id"], "lease_token": uuid4()}, "reported", sent=500) == "lease_lost"
    assert (await forwards(session, w.case_id))[0]["status"] == "pending"

    assert await finish(session, row, "reported", provider_ref="p-1", sent=450, ignored=50) == "forwarded"
    [stored] = await forwards(session, w.case_id)
    subset(stored, status="forwarded", sent_amount="450.00", ignored_amount="50.00", lease_token=None)
    assert stored["forwarded_at"] is not None

  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_a_payment_removed_while_its_report_was_in_flight_is_reverted_once_the_report_lands(self, session: AsyncSession) -> None:
    w = await case_world(session)
    payment_id = await insert_payment(session, w, w.invoice_id, 500)
    [row] = await claim(session, w.company_id)
    await run(session, "DELETE FROM invoice_payments WHERE id = :id", id=payment_id)
    assert await finish(session, row, "reported", sent=500, ignored=0) == "revert_pending"
    subset((await forwards(session, w.case_id))[0], status="revert_pending", last_error="payment_removed_in_flight")

    other = await case_world(session)
    gone = await insert_payment(session, other, other.invoice_id, 500)
    [in_flight] = await claim(session, other.company_id)
    await run(session, "DELETE FROM invoice_payments WHERE id = :id", id=gone)
    # The report did not get through: nothing to drop, it stays skipped.
    assert await finish(session, in_flight, "failed", error="CONNECTOR_REJECTED") == "skipped"

  @pytest.mark.needs_stub(STUB_CLAIM)
  async def test_refuses_a_claim_outside_its_bounds(self, session: AsyncSession) -> None:
    with pytest.raises(Exception, match="p_limit"):
      await claim_collection_forwards(session, 0, 60)
    with pytest.raises(Exception, match="p_lease_seconds"):
      await claim_collection_forwards(session, 10, 1)


class TestSeedCollectionForwards:
  @pytest.mark.needs_stub("api.invoices.collection_forwarding.seed_collection_forwards")
  async def test_records_the_handover_requests_payments_as_forwarded_a_removed_one_as_revert_pending_and_skips_refs_that_are_not_rows(
    self, session: AsyncSession
  ) -> None:
    w = await case_world(session)
    # Recorded before the handover: the case was preparing, so nothing was queued.
    await run(session, "UPDATE collection_cases SET submission_status = 'preparing', provider_case_ref = NULL WHERE id = :id", id=w.case_id)
    kept = await insert_payment(session, w, w.invoice_id, 100)
    removed_id = uuid4()
    foreign = await insert_payment(session, w, await insert_invoice(session, w.seed), 50)
    note = await insert_invoice(session, w.seed, credited_invoice_id=w.invoice_id, total=-40, subtotal=-32, vat_amount=-8, status="sent")
    assert await forwards(session, w.case_id) == []

    n = await seed_collection_forwards(
      session,
      w.case_id,
      [
        {"paymentRef": str(kept), "date": "2026-07-01", "amount": 100},
        {"paymentRef": str(removed_id), "date": "2026-07-01", "amount": 25},
        {"paymentRef": str(foreign), "date": "2026-07-01", "amount": 50},
        {"paymentRef": f"{w.invoice_id}:prior", "date": "2026-06-15", "amount": 75},
      ],
      [{"creditRef": str(note), "date": "2026-06-20", "amount": 40}],
    )
    assert n == 3
    # One call: the rows share created_at, so compare them in a fixed order.
    seeded = sorted(await forwards(session, w.case_id), key=lambda r: Decimal(r["amount"]), reverse=True)
    assert [(r["kind"], r["invoice_payment_id"] or r["credit_invoice_id"], r["status"], r["sent_amount"]) for r in seeded] == [
      ("payment", kept, "forwarded", "100.00"),
      ("credit_note", note, "forwarded", "40.00"),
      ("payment", removed_id, "revert_pending", "25.00"),
    ]
    # Removing a seeded payment reverts it at the provider.
    await run(session, "DELETE FROM invoice_payments WHERE id = :id", id=kept)
    assert next(r for r in await forwards(session, w.case_id) if r["invoice_payment_id"] == kept)["status"] == "revert_pending"

  @pytest.mark.needs_stub("api.invoices.collection_forwarding.seed_collection_forwards")
  async def test_turns_a_pending_row_of_a_seeded_payment_into_forwarded_never_a_second_report(self, session: AsyncSession) -> None:
    w = await case_world(session, status="submitted")
    payment_id = await insert_payment(session, w, w.invoice_id, 100)
    rows = await forwards(session, w.case_id)
    assert [r["status"] for r in rows] == ["pending"]
    await seed_collection_forwards(session, w.case_id, [{"paymentRef": str(payment_id), "date": "2026-07-02", "amount": 100}], [])
    rows = await forwards(session, w.case_id)
    assert [(r["status"], r["invoice_payment_id"]) for r in rows] == [("forwarded", payment_id)]


class TestCollectedPaymentGuards:
  async def test_cannot_be_deleted_directly_or_by_the_storno_path_nor_re_labelled_except_by_the_rebook_service(self, session: AsyncSession) -> None:
    w = await case_world(session)
    collected = await insert_payment(session, w, w.invoice_id, 300, source="collections")
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await session.execute(text("DELETE FROM invoice_payments WHERE id = :id"), {"id": collected})
    # The storno path (payment-sync deletePaymentRows) deletes as the service: in Fortknox the same statement.
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await session.execute(text("DELETE FROM invoice_payments WHERE id = :id"), {"id": collected})
    async with refused(session, "COLLECTED_PAYMENT_SOURCE_LOCKED"):
      await session.execute(text("UPDATE invoice_payments SET source = 'manual' WHERE id = :id"), {"id": collected})
    async with refused(session, "COLLECTED_PAYMENT_SOURCE_LOCKED"):
      await session.execute(text("UPDATE invoice_payments SET source = NULL WHERE id = :id"), {"id": collected})
    # Removing the invoice would take the row with it: refused as well.
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": w.invoice_id})
    # A sandbox flag alone, outside the teardown function, opens nothing.
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
      await session.execute(text("DELETE FROM invoice_payments WHERE id = :id"), {"id": collected})

    async with session.begin_nested():
      await session.execute(text("SELECT set_config('gnubok.collections_rebook', 'true', true)"))
      await session.execute(text("DELETE FROM invoice_payments WHERE id = :id"), {"id": collected})
      await session.execute(text("SELECT set_config('gnubok.collections_rebook', 'false', true)"))
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE id = :id", id=collected) == 0
    # It was never reported, so its removal reports nothing either.
    assert await forwards(session, w.case_id) == []

    # A legacy row (no source) may be given one, but never 'collections'.
    legacy = await insert_payment(session, w, w.invoice_id, 10, source=None)
    async with refused(session, "COLLECTED_PAYMENT_SOURCE_LOCKED"):
      await session.execute(text("UPDATE invoice_payments SET source = 'collections' WHERE id = :id"), {"id": legacy})
    await run(session, "UPDATE invoice_payments SET source = 'bank' WHERE id = :id", id=legacy)
    await run(session, "UPDATE invoice_payments SET source = 'manual' WHERE id = :id", id=legacy)
    assert await scalar(session, "SELECT source FROM invoice_payments WHERE id = :id", id=legacy) == "manual"


class TestAttentionAccessAndTeardown:
  @pytest.mark.needs_stub("api.agent.worklist_collections.collection_attention_case_ids")
  async def test_lists_a_failed_forward_and_an_amount_the_provider_does_not_hold_until_a_person_handles_them(self, session: AsyncSession) -> None:
    w = await case_world(session)
    failed_payment = await insert_payment(session, w, w.invoice_id, 100)
    excess_payment = await insert_payment(session, w, w.invoice_id, 200)
    await run(session, "UPDATE collection_payment_forwards SET status = 'failed', last_error = 'X' WHERE invoice_payment_id = :p", p=failed_payment)
    await run(
      session,
      """UPDATE collection_payment_forwards
            SET status = 'forwarded', forwarded_at = now(), sent_amount = 150, ignored_amount = 50
          WHERE invoice_payment_id = :p""",
      p=excess_payment,
    )

    async def reasons() -> list[str]:
      return sorted(r["reason"] for r in await collection_attention_case_ids(session, w.company_id) if r["case_id"] == w.case_id)

    assert await reasons() == ["forward_failed", "payment_excess"]
    await run(
      session,
      "UPDATE collection_payment_forwards SET attention_resolved_at = now(), attention_resolved_by = :u WHERE invoice_payment_id = :p",
      p=excess_payment,
      u=w.user_id,
    )
    assert await reasons() == ["forward_failed"]
    await run(session, "UPDATE collection_payment_forwards SET status = 'pending' WHERE invoice_payment_id = :p", p=failed_payment)
    assert await reasons() == []

  async def test_members_read_their_own_companys_forwards_only(self, session: AsyncSession) -> None:
    w = await case_world(session)
    await insert_payment(session, w, w.invoice_id, 100)
    outsider = await insert_user(session)
    other_company = await seed_company(session)
    await insert_company_member(session, other_company.company_id, outsider, "owner")

    own = select(func.count()).select_from(CollectionPaymentForward).where(CollectionPaymentForward.case_id == w.case_id)
    async with company_scope(session, w.user_id, w.company_id):
      assert (await session.execute(own)).scalar_one() == 1
    async with company_scope(session, outsider, other_company.company_id):
      assert (await session.execute(own)).scalar_one() == 0

  @pytest.mark.needs_stub("api.agent.worklist_collections.collection_attention_case_ids")
  async def test_members_of_another_company_see_no_attention_rows(self, session: AsyncSession) -> None:
    """The Att göra half of the members case: collection_attention_case_ids read as an outsider finds nothing."""
    w = await case_world(session)
    await insert_payment(session, w, w.invoice_id, 100)
    outsider = await insert_user(session)
    other_company = await seed_company(session)
    await insert_company_member(session, other_company.company_id, outsider, "owner")
    async with as_user(session, outsider, other_company.company_id):
      assert await collection_attention_case_ids(session, w.company_id) == []

  async def test_keeps_a_forward_to_its_cases_company_and_a_credit_forward_to_the_cases_invoice(self, session: AsyncSession) -> None:
    w = await case_world(session)
    other = await seed_company(session)
    async with refused(session, "belongs to its case's company"):
      await session.execute(
        text("""
          INSERT INTO collection_payment_forwards (company_id, case_id, kind, invoice_payment_id, amount, payment_date)
          VALUES (:c, :case, 'payment', :p, 1, '2026-07-01')
        """),
        {"c": other.company_id, "case": w.case_id, "p": uuid4()},
      )
    unrelated = await insert_invoice(
      session, w.seed, total=-10, subtotal=-8, vat_amount=-2, credited_invoice_id=await insert_invoice(session, w.seed), status="draft"
    )
    async with refused(session, "credits the case's invoice"):
      await session.execute(
        text("""
          INSERT INTO collection_payment_forwards (company_id, case_id, kind, credit_invoice_id, amount, payment_date)
          VALUES (:c, :case, 'credit_note', :n, 10, '2026-07-01')
        """),
        {"c": w.company_id, "case": w.case_id, "n": unrelated},
      )

  async def test_tears_down_a_sandbox_company_with_forwards_and_a_collected_payment_and_leaves_a_real_one_alone(self, session: AsyncSession) -> None:
    sandbox = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=sandbox.user_id, c=sandbox.company_id)
    connection_id = await insert_connection(session, sandbox, "fake")
    invoice_id = await insert_invoice(session, sandbox)
    case_id = await insert_case(session, sandbox.company_id, invoice_id, connection_id)
    await insert_payment(session, sandbox, invoice_id, 100)
    await insert_payment(session, sandbox, invoice_id, 200, source="collections")
    await insert_invoice(session, sandbox, credited_invoice_id=invoice_id, total=-50, subtotal=-40, vat_amount=-10, status="sent")
    assert len(await forwards(session, case_id)) == 2

    real = await case_world(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, false)", u=real.user_id, c=real.company_id)
    await insert_payment(session, real, real.invoice_id, 100)

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": sandbox.user_id})
    left = await scalar(
      session,
      """SELECT (SELECT count(*) FROM collection_payment_forwards WHERE company_id = :c)
              + (SELECT count(*) FROM invoice_payments WHERE company_id = :c)
              + (SELECT count(*) FROM collection_cases WHERE company_id = :c)""",
      c=sandbox.company_id,
    )
    assert left == 0
    assert len(await forwards(session, real.case_id)) == 1
