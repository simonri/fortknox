"""Port of tests/pg/kontantmetod-carried-settlement-guard.pg.test.ts: the two settlement backstops of
20261018131100_kontantmetod_cutoff_per_invoice_carry.sql (#3440), both kept SQL triggers.

- (d) guard_kontantmetod_carried_payment_row: a carried invoice cannot get a payment row dated on or before its carry
  (on invoice_payments and supplier_invoice_payments, whichever door writes it);
- (e) guard_kontantmetod_carried_cash_entry: a carried invoice cannot get a kontantmetod cash payment verifikat (revenue
  or cost plus moms), which would declare its moms a second time.

Both pass for an invoice that is not carried, and again once the carry is stornoed. The member-session door is
link_invoice_to_voucher, the python_service RPC api.invoices.voucher_matching.link_invoice_to_voucher_rpc, run under
the member's context.

Every case carries an invoice first, and the carry fixture links it through record_kontantmetod_cutoff_link, a
bookkeeping python_service RPC not ported yet: the cases wait for its stub (needs_stub). They were run once against a
stand-in that writes the marker and the link as the RPC does: 10 passed, and with the two guards disabled the 7 refusal
cases went red. The triggers themselves are also covered by test_pg_schema_04_functions.py.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.fixtures.kontantmetod_carry import (
  CashCompany,
  carry_customer_invoice,
  carry_supplier_invoice,
  insert_customer_invoice,
  insert_invoice_payment_row,
  insert_supplier_invoice,
  insert_supplier_payment_row,
  next_seq,
  seed_cash_company,
  storno_entry,
)
from api.tests.fixtures.pg import Line, as_user, insert_posted_journal_entry, refused, scalar
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.bookkeeping.kontantmetod_cutoff.record_kontantmetod_cutoff_link")]

PAYMENT_BEFORE_CUTOFF = "KONTANTMETOD_CARRIED_PAYMENT_BEFORE_CUTOFF"
CASH_ENTRY = "KONTANTMETOD_CARRIED_INVOICE_CASH_ENTRY"

CUSTOMER_CASH_LINES = (Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))
SUPPLIER_CASH_LINES = (Line("6110", debit_amount=400), Line("2641", debit_amount=100), Line("1930", credit_amount=500))

IDS = ARRAY(PG_UUID(as_uuid=True))


async def post_cash_entry(session: AsyncSession, company: CashCompany, *, source_type: str, source_id: UUID) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    fiscal_period_id=company.next_period_id,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=date(2027, 1, 14),
    description="Betalning",
    source_type=source_type,
    source_id=source_id,
    lines=CUSTOMER_CASH_LINES if source_type == "invoice_cash_payment" else SUPPLIER_CASH_LINES,
  )


class TestPaymentRowsForACarriedInvoice:
  """(d)"""

  async def test_refuses_a_customer_payment_row_dated_on_or_before_the_carry(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    async with refused(session, PAYMENT_BEFORE_CUTOFF):
      await insert_invoice_payment_row(session, company, invoice_id, date(2026, 12, 31))
    async with refused(session, PAYMENT_BEFORE_CUTOFF):
      await insert_invoice_payment_row(session, company, invoice_id, date(2026, 12, 1))

  async def test_refuses_a_supplier_payment_row_dated_on_or_before_the_carry(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    await carry_supplier_invoice(session, company, supplier_invoice_id)

    async with refused(session, PAYMENT_BEFORE_CUTOFF):
      await insert_supplier_payment_row(session, company, supplier_invoice_id, date(2026, 12, 31))

  async def test_takes_a_payment_row_dated_after_the_carry_and_refuses_moving_it_back(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)
    await carry_supplier_invoice(session, company, supplier_invoice_id)

    row_id = await insert_invoice_payment_row(session, company, invoice_id, date(2027, 1, 2))
    await insert_supplier_payment_row(session, company, supplier_invoice_id, date(2027, 1, 2))

    async with refused(session, PAYMENT_BEFORE_CUTOFF):
      await session.execute(text("UPDATE invoice_payments SET payment_date = '2026-12-31' WHERE id = :id"), {"id": row_id})

  async def test_refuses_the_row_from_a_member_session_as_well_the_link_rpc_door(self, session: AsyncSession) -> None:
    # link_invoice_to_voucher writes the row dated at the voucher: a clearing voucher dated in year 1 is refused by the
    # same guard.
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)
    voucher_id = await insert_posted_journal_entry(
      session,
      company.seeded,
      fiscal_period_id=company.fiscal_period_id,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=date(2026, 12, 20),
      description="Inbetalning",
      lines=(Line("1930", debit_amount=1250), Line("1510", credit_amount=1250)),
    )

    async with as_user(session, company.user_id, company.company_id):
      async with refused(session, PAYMENT_BEFORE_CUTOFF):
        await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, company.user_id, company.company_id, None)

  async def test_takes_any_date_for_an_invoice_that_is_not_carried_and_again_after_the_storno(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    plain = await insert_customer_invoice(session, company)
    await insert_invoice_payment_row(session, company, plain, date(2026, 12, 15))

    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)
    await storno_entry(session, company, carry)
    await storno_entry(session, company, supplier_carry)

    await insert_invoice_payment_row(session, company, invoice_id, date(2026, 12, 15))
    await insert_supplier_payment_row(session, company, supplier_invoice_id, date(2026, 12, 15))
    count = (
      await session.execute(
        text("SELECT count(*)::int FROM invoice_payments WHERE invoice_id = ANY(:ids)").bindparams(bindparam("ids", type_=IDS)),
        {"ids": [plain, invoice_id]},
      )
    ).scalar_one()
    assert count == 2


class TestCashPaymentVerifikatForACarriedInvoice:
  """(e)"""

  async def test_refuses_posting_an_invoice_cash_payment_for_a_carried_customer_invoice(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    async with refused(session, CASH_ENTRY):
      await post_cash_entry(session, company, source_type="invoice_cash_payment", source_id=invoice_id)

  async def test_refuses_posting_a_supplier_invoice_cash_payment_for_a_carried_supplier_invoice(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    await carry_supplier_invoice(session, company, supplier_invoice_id)

    async with refused(session, CASH_ENTRY):
      await post_cash_entry(session, company, source_type="supplier_invoice_cash_payment", source_id=supplier_invoice_id)

  async def test_refuses_a_cash_entry_inserted_already_posted(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    async with refused(session, CASH_ENTRY):
      await session.execute(
        text("""
          INSERT INTO journal_entries
            (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
             entry_date, description, source_type, source_id, status)
          VALUES (:id, :u, :c, :fp, :n, 'A', '2027-01-14', 'Betalning', 'invoice_cash_payment', :invoice, 'posted')
        """),
        {
          "id": uuid4(),
          "u": company.user_id,
          "c": company.company_id,
          "fp": company.next_period_id,
          "n": next_seq() % 1_000_000_000,
          "invoice": invoice_id,
        },
      )

  async def test_posts_the_cash_entry_for_an_invoice_that_is_not_carried_and_again_after_the_storno(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    plain = await insert_customer_invoice(session, company)
    await post_cash_entry(session, company, source_type="invoice_cash_payment", source_id=plain)

    invoice_id = await insert_customer_invoice(session, company)
    supplier_invoice_id = await insert_supplier_invoice(session, company)
    carry = await carry_customer_invoice(session, company, invoice_id)
    supplier_carry = await carry_supplier_invoice(session, company, supplier_invoice_id)
    await storno_entry(session, company, carry)
    await storno_entry(session, company, supplier_carry)

    customer_entry = await post_cash_entry(session, company, source_type="invoice_cash_payment", source_id=invoice_id)
    supplier_entry = await post_cash_entry(session, company, source_type="supplier_invoice_cash_payment", source_id=supplier_invoice_id)
    statuses = (
      (
        await session.execute(
          text("SELECT status FROM journal_entries WHERE id = ANY(:ids)").bindparams(bindparam("ids", type_=IDS)),
          {"ids": [customer_entry, supplier_entry]},
        )
      )
      .scalars()
      .all()
    )
    assert list(statuses) == ["posted", "posted"]

  async def test_leaves_the_other_source_types_of_a_carried_invoice_alone(self, session: AsyncSession) -> None:
    # A clearing (invoice_paid) and a rättelse are how a carried invoice is settled and corrected; only the moms-bearing
    # cash shape is refused.
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    entry_id = await insert_posted_journal_entry(
      session,
      company.seeded,
      fiscal_period_id=company.next_period_id,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=date(2027, 1, 14),
      description="Inbetalning",
      source_type="invoice_paid",
      source_id=invoice_id,
      lines=(Line("1930", debit_amount=1250), Line("1510", credit_amount=1250)),
    )
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"
