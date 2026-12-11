"""Port of tests/pg/bulk-book-link-several-dates.pg.test.ts: migration 20261015081500_bulk_book_link_rows_of_several_dates
(crm#1171), against bulk_book_transactions (python_service, api.transactions.bulk_book.bulk_book_transactions_rpc).

Linking bank rows to a posted verifikat no longer requires one date: one document, such as Stripe's monthly fee
invoice, is settled by fee rows of many days on the Stripe balance (1686). Building a NEW samlingsverifikat from rows
keeps the one-day rule, and a link keeps the one-direction rule, the sum check and the not-yet-booked check.

The port still refuses rows of several dates on the link path too (the pre-pin body): the three cases that need the
relaxation are behind the pin until banking.delta.19 brings function:bulk_book_transactions to it. withUserContext is
as_user; the TS's committing connection (linkAndCommit) is the call followed by commit_checks, the deferred triggers a
COMMIT fires.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.tests.banking.pg_world import as_user, rows, subset
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.port_manifest import behind_pin
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINKS_SEVERAL_DATES = behind_pin("db_objects", "function:bulk_book_transactions", "20261015081500: a link takes rows of several dates")


async def seed_tenant(session: AsyncSession) -> tuple[Seeded, UUID]:
  tenant = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      SELECT :u, :c, n, name, cls, atype, nbal, true
      FROM (VALUES
        ('1686', 'Fordringar för kontokort och kuponger', 1, 'asset',   'debit'),
        ('6570', 'Bankkostnader',                         6, 'expense', 'debit')
      ) AS t(n, name, cls, atype, nbal)
    """),
    {"u": tenant.user_id, "c": tenant.company_id},
  )
  stripe = await insert_cash_account(session, tenant.company_id, "1686", source="manual")
  return tenant, stripe


async def fee_row(session: AsyncSession, tenant: Seeded, stripe: UUID, amount: str, on: str) -> UUID:
  return await insert_transaction(
    session, tenant.company_id, tenant.user_id, amount=Decimal(amount), transaction_date=date.fromisoformat(on), cash_account_id=stripe
  )


async def fee_invoice_voucher(session: AsyncSession, tenant: Seeded, total: int) -> UUID:
  """Stripe's monthly fee invoice booked as its own verifikat: debit 6570, credit 1686."""
  return await insert_posted_journal_entry(
    session,
    tenant,
    entry_date=date(2026, 9, 30),
    voucher_number=1,
    description="Stripe avgifter september",
    lines=(Line("6570", debit_amount=total), Line("1686", credit_amount=total)),
  )


async def link(session: AsyncSession, tenant: Seeded, tx_ids: list[UUID], journal_entry_id: UUID) -> dict[str, Any]:
  await as_user(session, tenant.user_id)
  return await bulk_book_transactions_rpc(session, tx_ids, journal_entry_id, None, tenant.company_id)


async def link_and_commit(session: AsyncSession, tenant: Seeded, tx_ids: list[UUID], journal_entry_id: UUID) -> dict[str, Any]:
  result = await link(session, tenant, tx_ids, journal_entry_id)
  await commit_checks(session)
  return result


async def bank_line_links(session: AsyncSession, journal_entry_id: UUID) -> list[dict[str, Any]]:
  return await rows(
    session,
    "SELECT transaction_id, allocated_amount FROM transaction_voucher_links WHERE journal_entry_id = :je AND role = 'bank_line'",
    je=journal_entry_id,
  )


class TestLinkingRowsOfSeveralDatesToOnePostedVerifikat:
  @LINKS_SEVERAL_DATES
  async def test_links_a_month_of_stripe_fee_rows_and_the_next_months_late_fee_to_the_fee_invoice_verifikat(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fees = [
      await fee_row(session, tenant, stripe, "-3.25", "2026-09-03"),
      await fee_row(session, tenant, stripe, "-4.5", "2026-09-17"),
      await fee_row(session, tenant, stripe, "-3.25", "2026-09-17"),
      # A September usage fee Stripe draws on 2 October.
      await fee_row(session, tenant, stripe, "-12", "2026-10-02"),
    ]
    voucher = await fee_invoice_voucher(session, tenant, 23)

    result = await link_and_commit(session, tenant, fees, voucher)

    assert subset(result, {"ok": True, "mode": "link_existing", "linked_tx_count": 4, "tx_sum": Decimal(-23)})
    assert str(result["journal_entry_id"]) == str(voucher)
    links = await bank_line_links(session, voucher)
    assert sorted(str(r["transaction_id"]) for r in links) == sorted(str(f) for f in fees)
    assert sorted(Decimal(r["allocated_amount"]) for r in links) == [Decimal(-12), Decimal("-4.5"), Decimal("-3.25"), Decimal("-3.25")]
    # Several rows on one verifikat: the junction carries the link, not the pointer.
    pointers = await rows(session, "SELECT journal_entry_id FROM transactions WHERE id = ANY(CAST(:ids AS uuid[]))", ids=[str(f) for f in fees])
    assert all(r["journal_entry_id"] is None for r in pointers)

    # Linked rows are booked: a second link of any of them is refused.
    again = await link(session, tenant, [fees[0]], voucher)
    assert subset(again, {"ok": False, "code": "BULK_BOOK_TX_ALREADY_BOOKED"})

  @LINKS_SEVERAL_DATES
  async def test_still_refuses_rows_of_several_dates_whose_sum_is_not_the_verifikats_1686_net_and_links_none(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fees = [await fee_row(session, tenant, stripe, "-3.25", "2026-09-03"), await fee_row(session, tenant, stripe, "-4.5", "2026-09-17")]
    voucher = await fee_invoice_voucher(session, tenant, 23)

    result = await link(session, tenant, fees, voucher)

    assert subset(result, {"ok": False, "code": "BULK_BOOK_AMOUNT_MISMATCH", "details": {"tx_sum": Decimal("-7.75"), "voucher_bank_net": Decimal(-23)}})
    assert await bank_line_links(session, voucher) == []

  @LINKS_SEVERAL_DATES
  async def test_still_refuses_a_link_that_mixes_money_in_and_money_out(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    tx_rows = [await fee_row(session, tenant, stripe, "-30", "2026-09-03"), await fee_row(session, tenant, stripe, "7", "2026-09-17")]
    voucher = await fee_invoice_voucher(session, tenant, 23)

    result = await link(session, tenant, tx_rows, voucher)

    assert subset(result, {"ok": False, "code": "BULK_BOOK_DIRECTION_MISMATCH"})
    assert await bank_line_links(session, voucher) == []

  async def test_still_refuses_a_row_that_is_already_booked(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    other = await insert_posted_journal_entry(
      session,
      tenant,
      entry_date=date(2026, 9, 3),
      voucher_number=2,
      lines=(Line("6570", debit_amount="3.25"), Line("1686", credit_amount="3.25")),
    )
    booked = await insert_transaction(
      session,
      tenant.company_id,
      tenant.user_id,
      amount=Decimal("-3.25"),
      transaction_date=date(2026, 9, 3),
      cash_account_id=stripe,
      journal_entry_id=other,
    )
    free = await fee_row(session, tenant, stripe, "-19.75", "2026-09-17")
    voucher = await fee_invoice_voucher(session, tenant, 23)

    result = await link(session, tenant, [booked, free], voucher)

    assert subset(result, {"ok": False, "code": "BULK_BOOK_TX_ALREADY_BOOKED"})
    assert str(result["details"]["tx_id"]) == str(booked)


class TestANewSamlingsverifikatKeepsTheOneDayRule:
  async def test_refuses_rows_of_two_dates_with_bulk_book_date_mismatch(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fees = [await fee_row(session, tenant, stripe, "-3.25", "2026-09-03"), await fee_row(session, tenant, stripe, "-4.5", "2026-09-17")]

    await as_user(session, tenant.user_id)
    result = await bulk_book_transactions_rpc(
      session,
      fees,
      None,
      {
        "description": "Stripe-avgifter",
        "lines": [
          {"account_number": "6570", "debit_amount": Decimal("7.75"), "credit_amount": 0, "currency": "SEK"},
          {"account_number": "1686", "debit_amount": 0, "credit_amount": Decimal("7.75"), "currency": "SEK"},
        ],
      },
      tenant.company_id,
    )

    assert subset(result, {"ok": False, "code": "BULK_BOOK_DATE_MISMATCH"})
