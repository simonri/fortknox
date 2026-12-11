"""Port of tests/pg/collection-settlements.pg.test.ts: collected payments and payouts (migration
20261021120000_collection_settlements.sql, the recovered-loss shape of 20261021120700).

The three tables' shape guards and uniqueness, the RESTRICT references that keep a booked voucher and its archived
underlag, the source type collection_settlement with one live payout voucher per settlement, the collections payment
row unique per provider payment, the disconnect obligation counts (collection_obligation_counts, sql_keep) and the
sandbox teardown (cleanup_sandbox_user stays SQL) run against the kept triggers and constraints.

Accounted's RLS SELECT policies are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2). Dropped
under PLAN 4.1 step 4 (no roles or grants in Fortknox): the 'write none' half of the members case (authenticated had
SELECT only, its DELETE answered permission denied) and its has_table_privilege checks.
"""

from datetime import date
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import CollectionCollectedPayment, CollectionSettlement, CollectionSettlementLine
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company, step
from sqlalchemy import func, select, text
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


async def insert_returning(session: AsyncSession, table: str, base: dict[str, Any]) -> UUID:
  async with session.begin_nested():
    return (await session.execute(text(f"INSERT INTO {table} ({', '.join(base)}) VALUES ({', '.join(f':{k}' for k in base)}) RETURNING id"), base)).scalar_one()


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


async def insert_invoice(session: AsyncSession, seed: Seeded) -> UUID:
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
  return invoice_id


async def insert_case(session: AsyncSession, company_id: UUID, invoice_id: UUID, connection_id: UUID) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO collection_cases
          (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref,
           stage, claim_amount, outstanding_principal, bank_check)
        VALUES (:c, :i, :conn, 'handover', 'reminder', 'registered', :ref, 'reminder', 1000, 1000, '{"outcome":"pass"}'::jsonb)
        RETURNING id
      """),
      {"c": company_id, "i": invoice_id, "conn": connection_id, "ref": f"ref-{uuid4()}"},
    )
  ).scalar_one()


async def insert_document(session: AsyncSession, user_id: UUID, company_id: UUID) -> UUID:
  document_id = uuid4()
  await run(
    session,
    """INSERT INTO document_attachments (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
       VALUES (:id, :u, :c, 'avrakning.pdf', 'application/pdf', 1024, :path, :hash, 'system')""",
    id=document_id,
    u=user_id,
    c=company_id,
    path=f"documents/{company_id}/{document_id}.pdf",
    hash=uuid4().hex.ljust(64, "0"),
  )
  return document_id


async def world(session: AsyncSession, route: str = "connect") -> World:
  seed = await seed_company(session)
  connection_id = await insert_connection(session, seed, route)
  invoice_id = await insert_invoice(session, seed)
  case_id = await insert_case(session, seed.company_id, invoice_id, connection_id)
  return World(seed, connection_id, invoice_id, case_id)


async def insert_collected(session: AsyncSession, w: World, **cols: Any) -> UUID:
  base: dict[str, Any] = {
    "company_id": w.company_id,
    "case_id": w.case_id,
    "invoice_id": w.invoice_id,
    "provider_payment_ref": f"pay-{uuid4()}",
    "paid_at": date(2026, 7, 2),
    "total": 1100,
    "capital_paid": 1000,
    "to_agency": 100,
    **cols,
  }
  return await insert_returning(session, "collection_collected_payments", base)


async def insert_settlement(session: AsyncSession, w: World, **cols: Any) -> UUID:
  base: dict[str, Any] = {
    "company_id": w.company_id,
    "connection_id": w.connection_id,
    "provider_settlement_ref": f"stl-{uuid4()}",
    "payment_date": date(2026, 7, 5),
    "amount": 875,
    "currency": "SEK",
    "provider_status_ok": True,
    **cols,
  }
  return await insert_returning(session, "collection_settlements", base)


async def insert_line(session: AsyncSession, w: World, settlement_id: UUID, **cols: Any) -> UUID:
  base: dict[str, Any] = {
    "company_id": w.company_id,
    "settlement_id": settlement_id,
    "position": 0,
    "kind": "principal",
    "in_payout": True,
    "recipient": "creditor",
    "amount": 1000,
    "provider_type": "Capital/Creditor/CreditorMainClaim",
    "case_id": w.case_id,
    "invoice_id": w.invoice_id,
    "account_number": "1689",
    **cols,
  }
  return await insert_returning(session, "collection_settlement_lines", base)


async def posted_entry(session: AsyncSession, w: World, source_type: str, source_id: UUID | None = None) -> UUID:
  async with session.begin_nested():
    return await insert_posted_journal_entry(
      session,
      w.seed,
      voucher_number=next(_voucher_numbers),
      source_type=source_type,
      source_id=source_id,
      lines=[Line("1930", debit_amount=875), Line("1689", credit_amount=875)],
    )


async def obligations(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  row = (await session.execute(text("SELECT * FROM collection_obligation_counts(:c)"), {"c": company_id})).mappings().one()
  return dict(row)


class TestCollectedPayments:
  async def test_holds_one_row_per_case_and_provider_payment_on_its_own_case_and_invoice(self, session: AsyncSession) -> None:
    w = await world(session)
    ref = f"pay-{uuid4()}"
    await insert_collected(session, w, provider_payment_ref=ref)
    async with refused(session, "collection_collected_payments_once"):
      await insert_collected(session, w, provider_payment_ref=ref)

    other = await world(session)
    async with refused(session, "same company and invoice"):
      await insert_collected(session, w, invoice_id=other.invoice_id)
    async with refused(session, "same company and invoice"):
      await insert_collected(session, w, company_id=other.company_id)
    async with refused(session, "(?i)check"):
      await insert_collected(session, w, capital_paid=-1)

  async def test_keeps_its_identity_and_states_its_booking_and_review_shapes(self, session: AsyncSession) -> None:
    w = await world(session)
    collected_id = await insert_collected(session, w)
    async with refused(session, "keeps its company, case, invoice and provider reference"):
      await session.execute(text("UPDATE collection_collected_payments SET provider_payment_ref = 'other' WHERE id = :id"), {"id": collected_id})
    async with refused(session, "collection_collected_payments_booked_shape"):
      await session.execute(text("UPDATE collection_collected_payments SET status = 'booked' WHERE id = :id"), {"id": collected_id})
    async with refused(session, "collection_collected_payments_review_shape"):
      await session.execute(text("UPDATE collection_collected_payments SET status = 'needs_review' WHERE id = :id"), {"id": collected_id})
    await run(
      session,
      "UPDATE collection_collected_payments SET status = 'needs_review', review_reason = 'INVOICE_PAID_BOOK_FAILED' WHERE id = :id",
      id=collected_id,
    )

  async def test_keeps_the_voucher_and_the_payment_record_it_was_booked_with(self, session: AsyncSession) -> None:
    w = await world(session)
    entry_id = await posted_entry(session, w, "invoice_paid", w.invoice_id)
    document_id = await insert_document(session, w.user_id, w.company_id)
    collected_id = await insert_collected(session, w)
    await run(
      session,
      """UPDATE collection_collected_payments
            SET status = 'booked', booked_at = now(), invoice_payment_id = :p, journal_entry_id = :e, payment_record_document_id = :d
          WHERE id = :id""",
      id=collected_id,
      p=uuid4(),
      e=entry_id,
      d=document_id,
    )
    async with refused(session, "(?i)foreign key|violates|blocked|refus"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})

  async def test_allows_one_collections_payment_row_per_invoice_and_provider_payment(self, session: AsyncSession) -> None:
    w = await world(session)

    async def insert(ref: str | None, source: str) -> None:
      async with session.begin_nested():
        await session.execute(
          text("""
            INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref)
            VALUES (:u, :c, :i, '2026-07-02', 100, 'SEK', :source, :ref)
          """),
          {"u": w.user_id, "c": w.company_id, "i": w.invoice_id, "source": source, "ref": ref},
        )

    await insert("pay-1", "collections")
    async with refused(session, "invoice_payments_collections_ref_unique"):
      await insert("pay-1", "collections")
    # Another source with the same reference, or a row without one, is not affected.
    await insert("pay-1", "bank")
    await insert(None, "collections")
    await insert(None, "collections")


class TestSettlementsAndLines:
  async def test_holds_one_row_per_company_and_provider_settlement_on_a_connection_of_the_same_company(self, session: AsyncSession) -> None:
    w = await world(session)
    ref = f"stl-{uuid4()}"
    await insert_settlement(session, w, provider_settlement_ref=ref)
    async with refused(session, "collection_settlements_once"):
      await insert_settlement(session, w, provider_settlement_ref=ref)
    other = await world(session)
    async with refused(session, "same company"):
      await insert_settlement(session, w, connection_id=other.connection_id)
    # Another company may hold the same provider reference.
    await insert_settlement(session, other, provider_settlement_ref=ref)

  async def test_keeps_what_the_provider_said_and_states_the_booked_and_mapping_shapes(self, session: AsyncSession) -> None:
    w = await world(session)
    settlement_id = await insert_settlement(session, w)
    async with refused(session, "keeps its company, connection, reference, amount, date and currency"):
      await session.execute(text("UPDATE collection_settlements SET amount = 1 WHERE id = :id"), {"id": settlement_id})
    async with refused(session, "collection_settlements_booked_shape"):
      await session.execute(text("UPDATE collection_settlements SET status = 'booked' WHERE id = :id"), {"id": settlement_id})
    async with refused(session, "collection_settlements_mapping_shape"):
      await session.execute(text("UPDATE collection_settlements SET status = 'needs_mapping' WHERE id = :id"), {"id": settlement_id})
    await run(session, "UPDATE collection_settlements SET status = 'needs_mapping', needs_mapping_reason = 'vat_unconfirmed' WHERE id = :id", id=settlement_id)

  async def test_keeps_the_payout_voucher_and_the_settlement_pdf_lines_go_with_their_settlement(self, session: AsyncSession) -> None:
    w = await world(session)
    settlement_id = await insert_settlement(session, w)
    await insert_line(session, w, settlement_id)
    await insert_line(
      session,
      w,
      settlement_id,
      position=1,
      kind="agency_commission",
      recipient="agency",
      amount=125,
      tax_amount=31.25,
      case_id=None,
      invoice_id=None,
      account_number="6062",
    )
    entry_id = await posted_entry(session, w, "collection_settlement", settlement_id)
    document_id = await insert_document(session, w.user_id, w.company_id)
    await run(
      session,
      "UPDATE collection_settlements SET status = 'booked', journal_entry_id = :e, booked_at = now(), document_attachment_id = :d WHERE id = :id",
      id=settlement_id,
      e=entry_id,
      d=document_id,
    )
    async with refused(session, "(?i)foreign key|violates|blocked|refus"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})
    await run(
      session,
      """UPDATE collection_settlements SET status = 'ignored', ignored_reason = 'x', ignored_by = :u, ignored_at = now(),
                journal_entry_id = NULL, booked_at = NULL, document_attachment_id = NULL WHERE id = :id""",
      id=settlement_id,
      u=w.user_id,
    )
    await run(session, "DELETE FROM collection_settlements WHERE id = :id", id=settlement_id)
    assert await scalar(session, "SELECT count(*) FROM collection_settlement_lines WHERE settlement_id = :id", id=settlement_id) == 0

  async def test_a_booked_payout_whose_voucher_was_reversed_goes_back_to_a_person(self, session: AsyncSession) -> None:
    """The release after a storno."""
    w = await world(session)
    settlement_id = await insert_settlement(session, w)
    await insert_line(session, w, settlement_id, booked=True)
    entry_id = await posted_entry(session, w, "collection_settlement", settlement_id)
    document_id = await insert_document(session, w.user_id, w.company_id)
    collected_id = await insert_collected(session, w, settlement_id=settlement_id)
    await run(
      session,
      """UPDATE collection_settlements SET status = 'booked', journal_entry_id = :e, booked_at = now(), document_attachment_id = :d,
                provider_acknowledged_at = now() WHERE id = :id""",
      id=settlement_id,
      e=entry_id,
      d=document_id,
    )
    # The same writes as lib/collections/settlement-reversal.ts, in its order.
    await run(
      session, "UPDATE collection_collected_payments SET settlement_id = NULL WHERE company_id = :c AND settlement_id = :s", c=w.company_id, s=settlement_id
    )
    await run(session, "UPDATE collection_settlement_lines SET booked = false WHERE company_id = :c AND settlement_id = :s", c=w.company_id, s=settlement_id)
    await run(
      session,
      """UPDATE collection_settlements SET status = 'needs_mapping', needs_mapping_reason = 'voucher_reversed', journal_entry_id = NULL,
                booked_at = NULL, booked_by = NULL, document_attachment_id = NULL, provider_acknowledged_at = NULL, booking_lease_until = NULL
          WHERE company_id = :c AND id = :id AND journal_entry_id = :e""",
      c=w.company_id,
      id=settlement_id,
      e=entry_id,
    )
    row = (await session.execute(text("SELECT status, journal_entry_id FROM collection_settlements WHERE id = :id"), {"id": settlement_id})).one()
    assert (row.status, row.journal_entry_id) == ("needs_mapping", None)
    assert await scalar(session, "SELECT settlement_id FROM collection_collected_payments WHERE id = :id", id=collected_id) is None
    assert (await obligations(session, w.company_id))["unbooked_settlements"] == 1

  async def test_a_line_names_only_a_case_and_an_invoice_of_its_own_company_keeps_its_amounts_and_takes_a_four_digit_account(
    self, session: AsyncSession
  ) -> None:
    w = await world(session)
    other = await world(session)
    settlement_id = await insert_settlement(session, w)
    async with refused(session, "case of the same company"):
      await insert_line(session, w, settlement_id, case_id=other.case_id, invoice_id=None)
    async with refused(session, "invoice of the same company"):
      await insert_line(session, w, settlement_id, case_id=None, invoice_id=other.invoice_id)
    async with refused(session, "(?i)check"):
      await insert_line(session, w, settlement_id, account_number="19300")
    async with refused(session, "(?i)check"):
      await insert_line(session, w, settlement_id, kind="bonus")
    line_id = await insert_line(session, w, settlement_id)
    async with refused(session, "collection_settlement_lines_position"):
      await insert_line(session, w, settlement_id)
    async with refused(session, "keeps its settlement, position, kind and amounts"):
      await session.execute(text("UPDATE collection_settlement_lines SET amount = 1 WHERE id = :id"), {"id": line_id})
    # The account may be chosen by a person.
    await run(session, "UPDATE collection_settlement_lines SET account_number = '6062', account_chosen_by = :u WHERE id = :id", id=line_id, u=w.user_id)

  async def test_a_collected_payment_points_at_the_payout_that_paid_it_out_removing_the_payout_clears_the_link(self, session: AsyncSession) -> None:
    w = await world(session)
    settlement_id = await insert_settlement(session, w)
    collected_id = await insert_collected(session, w, settlement_id=settlement_id)
    await run(session, "DELETE FROM collection_settlements WHERE id = :id", id=settlement_id)
    assert await scalar(session, "SELECT settlement_id FROM collection_collected_payments WHERE id = :id", id=collected_id) is None


class TestCollectionSettlementSourceType:
  async def test_accepts_the_source_type_and_allows_one_live_payout_voucher_per_settlement(self, session: AsyncSession) -> None:
    w = await world(session)
    settlement_id = await insert_settlement(session, w)
    await posted_entry(session, w, "collection_settlement", settlement_id)
    async with refused(session, "journal_entries_collection_settlement_live_unique"):
      await posted_entry(session, w, "collection_settlement", settlement_id)
    # Another settlement, or a voucher without a source, is not affected.
    await posted_entry(session, w, "collection_settlement", await insert_settlement(session, w))
    await posted_entry(session, w, "collection_settlement", None)
    async with refused(session, "journal_entries_source_type_check"):
      await posted_entry(session, w, "collection_settlement_x", None)


class TestMembers:
  async def test_members_read_their_own_companys_rows_only(self, session: AsyncSession) -> None:
    w = await world(session)
    await insert_collected(session, w)
    settlement_id = await insert_settlement(session, w)
    await insert_line(session, w, settlement_id)
    outsider = await insert_user(session)
    other_company = await seed_company(session)
    await insert_company_member(session, other_company.company_id, outsider, "owner")

    for model in (CollectionCollectedPayment, CollectionSettlement, CollectionSettlementLine):
      async with company_scope(session, w.user_id, w.company_id):
        assert (await session.execute(select(func.count()).select_from(model).where(model.company_id == w.company_id))).scalar_one() == 1
      async with company_scope(session, outsider, other_company.company_id):
        assert (await session.execute(select(func.count()).select_from(model).where(model.company_id == w.company_id))).scalar_one() == 0


class TestObligationCounts:
  async def test_counts_unbooked_collected_payments_and_settlements_and_lets_booked_or_ignored_ones_go(self, session: AsyncSession) -> None:
    w = await world(session)
    await run(
      session, "UPDATE collection_cases SET is_open = false, stage = 'closed_paid', close_reason = 'paid', closed_at = now() WHERE id = :id", id=w.case_id
    )
    assert await obligations(session, w.company_id) == {"open_cases": 0, "unbooked_collected_payments": 0, "unbooked_settlements": 0}

    collected_id = await insert_collected(session, w)
    settlement_id = await insert_settlement(session, w)
    assert await obligations(session, w.company_id) == {"open_cases": 0, "unbooked_collected_payments": 1, "unbooked_settlements": 1}

    await run(session, "UPDATE collection_collected_payments SET status = 'needs_review', review_reason = 'x' WHERE id = :id", id=collected_id)
    await run(session, "UPDATE collection_settlements SET status = 'needs_mapping', needs_mapping_reason = 'x' WHERE id = :id", id=settlement_id)
    assert await obligations(session, w.company_id) == {"open_cases": 0, "unbooked_collected_payments": 1, "unbooked_settlements": 1}

    await run(session, "UPDATE collection_collected_payments SET status = 'ignored' WHERE id = :id", id=collected_id)
    await run(
      session,
      "UPDATE collection_settlements SET status = 'ignored', ignored_reason = 'x', ignored_by = :u, ignored_at = now() WHERE id = :id",
      id=settlement_id,
      u=w.user_id,
    )
    assert await obligations(session, w.company_id) == {"open_cases": 0, "unbooked_collected_payments": 0, "unbooked_settlements": 0}

  async def test_an_unbooked_settlement_holds_the_connection_against_disconnect(self, session: AsyncSession) -> None:
    w = await world(session)
    await run(
      session, "UPDATE collection_cases SET is_open = false, stage = 'closed_paid', close_reason = 'paid', closed_at = now() WHERE id = :id", id=w.case_id
    )
    await insert_settlement(session, w)
    async with refused(session, "COLLECTIONS_DISCONNECT_BLOCKED: 0 open cases, 0 unbooked collected payments, 1 unbooked settlements"):
      await session.execute(
        text("UPDATE collection_connections SET state = 'disconnected', ended_at = now(), ended_by = :u WHERE id = :id"),
        {"id": w.connection_id, "u": w.user_id},
      )


class TestSandboxTeardown:
  async def test_removes_a_sandbox_companys_booked_collected_payments_and_settlements_with_their_vouchers_and_documents(self, session: AsyncSession) -> None:
    sandbox = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=sandbox.user_id, c=sandbox.company_id)
    connection_id = await insert_connection(session, sandbox, "fake")
    invoice_id = await insert_invoice(session, sandbox)
    case_id = await insert_case(session, sandbox.company_id, invoice_id, connection_id)
    w = World(sandbox, connection_id, invoice_id, case_id)

    payment_entry = await posted_entry(session, w, "invoice_paid", invoice_id)
    record = await insert_document(session, sandbox.user_id, sandbox.company_id)
    collected_id = await insert_collected(session, w)
    settlement_id = await insert_settlement(session, w)
    await insert_line(session, w, settlement_id)
    payout_entry = await posted_entry(session, w, "collection_settlement", settlement_id)
    pdf = await insert_document(session, sandbox.user_id, sandbox.company_id)
    await run(
      session,
      """UPDATE collection_collected_payments
            SET status = 'booked', booked_at = now(), booked_by = :u, invoice_payment_id = :p, journal_entry_id = :e,
                payment_record_document_id = :d, settlement_id = :s
          WHERE id = :id""",
      id=collected_id,
      p=uuid4(),
      e=payment_entry,
      d=record,
      u=sandbox.user_id,
      s=settlement_id,
    )
    await run(
      session,
      """UPDATE collection_settlements
            SET status = 'booked', booked_at = now(), booked_by = :u, journal_entry_id = :e, document_attachment_id = :d
          WHERE id = :id""",
      id=settlement_id,
      e=payout_entry,
      d=pdf,
      u=sandbox.user_id,
    )

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": sandbox.user_id})
    for table in ("collection_collected_payments", "collection_settlements", "collection_settlement_lines"):
      assert await scalar(session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=sandbox.company_id) == 0


class TestRecoveredLoss:
  async def test_books_a_payment_on_a_recovery_decision_instead_of_a_payment_row_never_on_both_and_never_on_neither(self, session: AsyncSession) -> None:
    w = await world(session)
    entry_id = await posted_entry(session, w, "customer_loss", uuid4())
    collected_id = await insert_collected(session, w)

    async def book(write_off_id: UUID | None, invoice_payment_id: UUID | None) -> None:
      await session.execute(
        text("""
          UPDATE collection_collected_payments SET status = 'booked', booked_at = now(), journal_entry_id = :e,
                 write_off_id = :w, invoice_payment_id = :p WHERE id = :id
        """),
        {"id": collected_id, "e": entry_id, "w": write_off_id, "p": invoice_payment_id},
      )

    async with refused(session, "collection_collected_payments_booked_shape"):
      await book(None, None)
    async with refused(session, "collection_collected_payments_one_booking"):
      await book(uuid4(), uuid4())
    write_off_id = uuid4()
    async with session.begin_nested():
      await book(write_off_id, None)
    row = (await session.execute(text("SELECT status, write_off_id FROM collection_collected_payments WHERE id = :id"), {"id": collected_id})).one()
    assert (row.status, row.write_off_id) == ("booked", write_off_id)
