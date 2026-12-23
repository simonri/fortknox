"""Port of tests/pg/foreign-row-match-dialog.pg.test.ts: the Transactions page's "Matcha mot befintlig verifikation" for
a row on a cash account kept in another currency.

An own transfer booked from the SEK row by category onto the USD account's ledger leaves the verifikat's line on that
ledger in kronor only. The USD account's own row belongs to the same verifikat, and linking it is the only way its line
gets an amount in USD. The candidate route dropped every candidate it could not express in the account's currency, so
the dialog offered nothing and the row could not be matched from the app at all. Here both routes run with nothing
replaced, the triggers and the bank-anchor guards included."""

from datetime import date
from uuid import UUID

import httpx
import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry
from api.tests.reconciliation.rows import cash_account, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 11, 12)


async def transfer(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  """A SEK deposit of 47 250 kr booked from its row onto the USD account's ledger, and that account's own row of
  -5 000 USD, open."""
  sek = await cash_account(session, s.company_id, "1930", is_primary=True)
  usd = await cash_account(session, s.company_id, "1982", currency="USD")
  sek_row = await transaction(session, s, 47250, DAY, cash_account_id=sek)
  entry = await insert_posted_bank_journal_entry(
    session,
    s,
    transaction_id=sek_row,
    voucher_number=1,
    lines=(Line("1930", debit_amount=47250), Line("1982", credit_amount=47250)),
    entry_date=DAY,
  )
  await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry, "t": sek_row})
  return entry, await transaction(session, s, -5000, DAY, currency="USD", cash_account_id=usd)


class TestMatchaMotBefintligVerifikationForARowOnACurrencyAccount:
  async def test_offers_the_verifikat_that_booked_the_transfer_in_kronor_unscored_and_links_the_usd_row_to_it(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    entry, usd_row = await transfer(session, tenant)

    offered = await client.get(
      "/reconciliation/bank/unmatched-entries",
      params={"account_number": "1982", "transaction_id": str(usd_row), "date_from": "2026-10-13", "date_to": "2026-12-12"},
    )
    assert offered.status_code == 200
    body = offered.json()
    assert [c["journal_entry_id"] for c in body["data"]] == [str(entry)]
    # Not scored against the row: its line states no amount in USD.
    assert "confidence" not in body["data"][0]
    assert float(body["data"][0]["credit_amount"]) == 47250
    assert body["not_rankable_reason"] == "gl_lines_missing_currency_amount"

    linked = await client.post(
      "/reconciliation/bank/link", json={"transaction_id": str(usd_row), "account_number": "1982", "journal_entry_id": str(entry)}
    )
    assert linked.status_code == 200
    assert (await tx_row(session, usd_row))["journal_entry_id"] == str(entry)
