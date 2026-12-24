"""Port of tests/pg/bank-row-open-read.pg.test.ts (39 with its parameters): one answer to "is this bank row open work?" at
every door. The same row of every shape goes through each door that asks and each must give the one answer
public.bank_row_anchors holds (test_pg_bank_row_anchors.py pins the database's side). The doors' answers are compared as one
dict, so a broken rule names every door it breaks.

searchUnmatchedOutgoingTransactions is GET /transactions/unmatched-outgoing here. Doors other modules own wait as
needs_stub: collections' bank check (invoicing.api.16), the receipt hunt's read of open_bank_rows (purchasing.delta.09; the
shapes its old-pin read already answers run) and the two MCP tools (mcp.api.04)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.voucher_duplicate_check import detect_voucher_duplicates
from api.cash_accounts.service import has_open_transactions
from api.expenses.receipt_hunt.hunt import fetch_candidate_transactions
from api.invoices.collections_bank_check import load_unexplained_inbound_rows
from api.models.user import User
from api.reconciliation.bank_reconciliation import get_reconciliation_status
from api.reconciliation.items import list_account_items
from api.tests.banking.pg_world import insert_transaction, rows
from api.tests.fixtures.bank_row_shapes import AMOUNT, DATE, SHAPES, Books, Shape, books, entry, link, reverse, row, set_pointer
from api.tests.fixtures.mcp import ConnectFixture, mcp_call
from api.tests.fixtures.pg import as_user, insert_company_member, set_active_company
from api.transactions.booking_duplicate import detect_booked_duplicate_transaction
from api.transactions.is_booked import assert_transaction_bookable, decide_bank_row_rebooking
from api.transactions.purchases_without_underlag import fetch_purchases_without_underlag
from api.transactions.unbooked import count_unbooked_bank_transactions
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

every_shape = pytest.mark.parametrize("shape", list(SHAPES))

HUNT = pytest.mark.needs_stub("api.expenses.receipt_hunt.hunt.fetch_candidate_transactions on open_bank_rows (purchasing.delta.09)")
# Where `journal_entry_id IS NULL`, the hunt's read at the old pin, is not the anchor's answer.
HUNT_READS_THE_POINTER: set[Shape] = {
  "stale_pointer",
  "correction_reversed",
  "correction_left_the_bank",
  "link_posted",
  "link_corrected",
  "payment_posted",
  "payment_corrected",
}


async def sign_in(session: AsyncSession, user: User, b: Books) -> None:
  """The client's user as a member of the books' company, which is their active one."""
  await insert_company_member(session, b.company_id, user.id, "member")
  await set_active_company(session, user.id, b.company_id)


async def bank_row(session: AsyncSession, b: Books, amount: int | str) -> str:
  return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=amount, cash_account_id=b.cash)


async def item_buckets(session: AsyncSession, b: Books, start: str, end: str) -> dict[str, str]:
  listed = await list_account_items(session, b.company_id, f"bank:{b.cash}", window_from=start, window_to=end)
  assert listed is not None
  return {str(item["item_id"]): item["bucket"] for item in listed["items"]}


class TestEveryShape:
  @every_shape
  async def test_money_in_the_gate_and_the_lists_give_one_answer(self, session: AsyncSession, shape: Shape) -> None:
    expected = SHAPES[shape]
    b = await books(session)
    tx = await row(session, b, shape, AMOUNT)

    doors: dict[str, Any] = {}
    answers: dict[str, Any] = {
      "open_bank_rows": expected.open,
      "count_unbooked": 1 if expected.open else 0,
      "has_open_transactions": expected.open,
      "account_items": "matched" if expected.booked else "ignored" if shape == "ignored" else "unmatched_external",
    }
    async with as_user(session, b.user_id, b.company_id):
      unbooked = await rows(session, "SELECT id FROM open_bank_rows WHERE company_id = :c", c=b.company_id)
      doors["open_bank_rows"] = tx in {r["id"] for r in unbooked}
      doors["count_unbooked"] = (await count_unbooked_bank_transactions(session, b.company_id))["total"]
      doors["has_open_transactions"] = await has_open_transactions(session, b.company_id, b.cash)
      doors["account_items"] = (await item_buckets(session, b, "2026-01-01", "2026-12-31")).get(str(tx))

      if expected.gate:
        [stored] = await rows(session, "SELECT id, journal_entry_id, reconciliation_method, is_ignored FROM transactions WHERE id = :t", t=tx)
        gate = await decide_bank_row_rebooking(session, b.company_id, stored, replace=False)
        doors["gate"] = f"refuse:{gate['via']}" if gate["outcome"] == "refuse" else gate["outcome"]
        answers["gate"] = expected.gate
        if shape != "ignored":
          doors["bookable"] = (await assert_transaction_bookable(session, b.company_id, stored))["ok"]
          answers["bookable"] = expected.gate == "open"
    assert doors == answers

  @every_shape
  async def test_money_out_the_purchase_lists_give_the_same_answer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, shape: Shape) -> None:
    b = await books(session)
    tx = str(await row(session, b, shape, -AMOUNT))

    async with as_user(session, b.user_id, b.company_id):
      purchases = await fetch_purchases_without_underlag(session, b.company_id, lookback_months=1200)
    await sign_in(session, user, b)
    outgoing = await client.get("/transactions/unmatched-outgoing")
    assert outgoing.status_code == 200

    doors = {
      "purchases_without_underlag": tx in {str(r["id"]) for r in purchases},
      "unmatched_outgoing": tx in {r["id"] for r in outgoing.json()["data"]},
    }
    assert doors == dict.fromkeys(doors, SHAPES[shape].open)

  @pytest.mark.parametrize("shape", [pytest.param(s, marks=HUNT) if s in HUNT_READS_THE_POINTER else s for s in SHAPES])
  async def test_money_out_the_receipt_hunt_gives_the_same_answer(self, session: AsyncSession, shape: Shape) -> None:
    b = await books(session)
    tx = str(await row(session, b, shape, -AMOUNT))
    async with as_user(session, b.user_id, b.company_id):
      hunted = await fetch_candidate_transactions(session, str(b.company_id))
    assert (tx in {r["id"] for r in hunted}) is SHAPES[shape].open

  @pytest.mark.needs_stub("api.invoices.collections_bank_check.load_unexplained_inbound_rows")
  @every_shape
  async def test_money_in_the_collections_bank_check_gives_the_same_answer(self, session: AsyncSession, shape: Shape) -> None:
    b = await books(session)
    tx = str(await row(session, b, shape, AMOUNT))
    async with as_user(session, b.user_id, b.company_id):
      inbound = await load_unexplained_inbound_rows(session, b.company_id, invoice_date="2026-01-01", today="2026-12-31")
    assert (tx in {str(r["id"]) for r in inbound}) is SHAPES[shape].open

  @pytest.mark.needs_stub("mcp:src/extensions/general/mcp-server/server.ts reconciliation tools")
  @every_shape
  async def test_money_in_the_mcp_tools_give_the_same_answer(self, connect: ConnectFixture, session: AsyncSession, user: User, shape: Shape) -> None:
    expected = SHAPES[shape]
    b = await books(session)
    tx = str(await row(session, b, shape, AMOUNT))
    await sign_in(session, user, b)
    period = {"date_from": "2026-03-01", "date_to": "2026-03-31", "dry_run": True, "confidence_threshold": 0.5}
    auto = await mcp_call(connect, "gnubok_auto_match_period", period)
    receipts = await mcp_call(connect, "gnubok_receipt_matcher", {"limit": 20})
    assert auto["scanned_transactions"] == (1 if expected.open else 0)
    assert (tx in {t["id"] for t in receipts["transactions"]}) is expected.open


async def stale_row(session: AsyncSession, b: Books, amount: int | str, original: UUID) -> str:
  tx = await bank_row(session, b, amount)
  await set_pointer(session, UUID(tx), original)
  await reverse(session, original)
  return tx


class TestReadersThatNameTheVerifikat:
  async def test_the_status_and_the_list_read_a_stale_pointer_alike_on_the_rows_own_date(self, session: AsyncSession) -> None:
    b = await books(session)
    february_entry = await entry(session, b, AMOUNT, entry_date=DATE.replace(month=2, day=20))
    tx = await stale_row(session, b, AMOUNT, february_entry)

    async with as_user(session, b.user_id, b.company_id):
      march = await get_reconciliation_status(session, b.company_id, "2026-03-01", "2026-03-31", "1930", "SEK", str(b.cash), True)
      february = await get_reconciliation_status(session, b.company_id, "2026-02-01", "2026-02-28", "1930", "SEK", str(b.cash), True)
      buckets = await item_buckets(session, b, "2026-03-01", "2026-03-31")
    assert (march["bank_transaction_count"], march["unmatched_transaction_count"]) == (1, 1)
    assert february["bank_transaction_count"] == 0
    assert buckets.get(tx) == "unmatched_external"

  async def test_the_booking_guard_reads_a_sibling_with_a_stale_pointer_as_open_not_as_a_booked_twin(self, session: AsyncSession) -> None:
    b = await books(session)
    sibling = await bank_row(session, b, "-345.5")
    original = await entry(session, b, Decimal("-345.5"))
    await set_pointer(session, UUID(sibling), original)
    target = await bank_row(session, b, "-345.5")
    asked = {"id": target, "date": DATE.isoformat(), "amount": Decimal("-345.5"), "currency": "SEK", "cash_account_id": str(b.cash)}
    async with as_user(session, b.user_id, b.company_id):
      booked_twin = await detect_booked_duplicate_transaction(session, b.company_id, asked)
    assert booked_twin is not None

    await reverse(session, original)
    async with as_user(session, b.user_id, b.company_id):
      assert await detect_booked_duplicate_transaction(session, b.company_id, asked) is None

  async def test_the_voucher_check_warns_on_a_row_booked_through_a_link_as_on_a_pointer(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await bank_row(session, b, 2222)
    await link(session, b, UUID(tx), await entry(session, b, 2222), 2222)
    voucher = {
      "entry_date": DATE.isoformat(),
      "description": "Inbetalning kund",
      "lines": [
        {"account_number": "1930", "debit_amount": 2222, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 2222},
      ],
    }
    async with as_user(session, b.user_id, b.company_id):
      warnings = await detect_voucher_duplicates(session, b.company_id, voucher)
    assert tx in str(warnings)
