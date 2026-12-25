"""Port of src/lib/reports/__tests__/ar-reconciliation.test.ts, over real invoices and verifikat where the TS had a JS twin of the
RPC and a mocked closingBalanceOf."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import ar_ledger, ar_reconciliation, reskontra_balance_date
from api.reports.ar_ledger import generate_ar_ledger
from api.reports.ar_reconciliation import generate_ar_reconciliation
from api.reports.trial_balance import closing_balance_of
from api.tests.reports.conftest import Books
from api.tests.reports.reskontra_rows import payout, write_rows
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
  """The books' year 2026 is running."""
  for module in (ar_ledger, reskontra_balance_date):
    monkeypatch.setattr(module, "today_iso_stockholm", lambda: "2026-10-10")


def invoice(total: float, **columns: Any) -> Row:
  return {"due_date": "2026-06-01", "status": "sent", "total": total, "paid_amount": 0, **columns}


async def booked(books: Books, amount: float, account: str = "1510") -> None:
  """What the year's verifikat leave on the account."""
  if amount:
    side = (amount, 0) if amount > 0 else (0, -amount)
    await books.verifikat("2026-02-01", (account, *side), ("3001", *reversed(side)))


async def reconcile(books: Books, invoices: list[Row], amount: float, **tables: list[Row]) -> dict[str, Any]:
  await write_rows(books, {"invoices": invoices, **tables})
  await booked(books, amount)
  return await generate_ar_reconciliation(books.session, books.company_id, str(books.period_id))


def figures(result: dict[str, Any]) -> tuple[Any, ...]:
  return tuple(result[key] for key in ("ar_ledger_total", "account_1510_balance", "difference", "is_reconciled"))


class TestArReconciliation:
  async def test_only_reads_fakturor_of_the_live_register(self, books: Books) -> None:
    quote = invoice(800, document_type="quote", quote_status="sent", valid_until="2026-06-01")
    result = await reconcile(books, [invoice(1000), invoice(900, document_type="proforma"), quote], 1000)
    assert figures(result) == (1000, 1000, 0, True)
    assert result["as_of_date"] is None

  async def test_reconciled_when_the_ledger_matches_1510(self, books: Books) -> None:
    assert figures(await reconcile(books, [invoice(5000, paid_amount=2000), invoice(3000)], 6000)) == (6000, 6000, 0, True)

  async def test_detects_a_difference(self, books: Books) -> None:
    # A manual 1 000 debit on 1510 beside the invoice.
    assert figures(await reconcile(books, [invoice(5000)], 6000)) == (5000, 6000, -1000, False)

  async def test_zero_balances_without_data(self, books: Books) -> None:
    assert figures(await reconcile(books, [], 0)) == (0, 0, 0, True)

  async def test_a_company_without_invoices(self, books: Books) -> None:
    assert figures(await reconcile(books, [], 3000)) == (0, 3000, -3000, False)

  async def test_reads_1510_and_1513_of_this_year_and_nothing_else(self, books: Books) -> None:
    await booked(books, 500, "1513")
    await booked(books, 99, "1512")
    assert figures(await reconcile(books, [invoice(1500)], 1000)) == (1500, 1500, 0, True)

  async def test_counts_the_opening_balance_carried_from_earlier_years(self, books: Books) -> None:
    """crm#1296: 4 000 from last year and 1 000 of this year close at 5 000."""
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-11-01", ("1510", 4000, 0), ("3001", 0, 4000), fiscal_period_id=last_year)
    invoices = [invoice(2500, invoice_date="2025-11-01"), invoice(1500, invoice_date="2025-11-01"), invoice(1000)]
    assert figures(await reconcile(books, invoices, 1000)) == (5000, 5000, 0, True)

  async def test_a_failed_balance_read_fails_the_reconciliation(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar_reconciliation, "closing_balance_of", AsyncMock(side_effect=RuntimeError("get_trial_balance_aggregates failed")))
    with pytest.raises(RuntimeError, match="get_trial_balance_aggregates failed"):
      await reconcile(books, [invoice(1000)], 0)

  async def test_a_failed_ledger_read_fails_it_too(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ar_ledger, "fetch_ar_ledger_invoices", AsyncMock(side_effect=RuntimeError("get_ar_ledger_invoices failed")))
    with pytest.raises(RuntimeError, match="get_ar_ledger_invoices failed"):
      await reconcile(books, [], 0)

  async def test_converts_foreign_currency_to_kronor(self, books: Books) -> None:
    result = await reconcile(books, [invoice(225, paid_amount=25, currency="EUR", exchange_rate=11), invoice(1000)], 3200)
    assert figures(result) == (3200, 3200, 0, True)
    assert result["unconverted_fx_count"] == 0

  async def test_an_invoice_without_a_rate_leaves_it_unreconciled(self, books: Books) -> None:
    """The numbers match, but a row was left out: BFL 5 kap wants the year not stamped Avstämd."""
    result = await reconcile(books, [invoice(100, currency="EUR"), invoice(500)], 500)
    assert result["unconverted_fx_count"] == 1
    assert figures(result) == (500, 500, 0, False)

  async def test_includes_partially_paid_invoices(self, books: Books) -> None:
    assert figures(await reconcile(books, [invoice(15625, paid_amount=15000, status="partially_paid")], 625)) == (625, 625, 0, True)

  async def test_rounds_to_ore(self, books: Books) -> None:
    result = await reconcile(books, [invoice(100.1, paid_amount=33.33)], 66.77)
    assert [str(result["ar_ledger_total"]), str(result["account_1510_balance"])] == ["66.77", "66.77"]
    assert (result["difference"], result["is_reconciled"]) == (0, True)

  async def test_a_credit_set_off_against_a_new_invoice_counts_once(self, books: Books) -> None:
    """crm#1059: the credit note's own verifikat is the new invoice's payment row."""
    result = await reconcile(
      books,
      [
        invoice(-40000, id="cn", paid_amount=None, journal_entry_id="je-cn"),
        invoice(50000, id="new", paid_amount=40000, journal_entry_id="je-new", invoice_date="2026-09-20"),
      ],
      10000,
      invoice_payments=[{"invoice_id": "new", "journal_entry_id": "je-cn", "amount": 40000, "payment_date": "2026-09-10"}],
    )
    assert figures(result) == (10000, 10000, 0, True)


class TestACreditedInvoiceAndItsCreditNote:
  """crm#1537: Kreditera books the credit note's own verifikat and moves the original to 'credited'; 1510 nets the pair."""

  ORIGINAL = invoice(50000, id="original", customer_id="cust-a", status="credited", journal_entry_id="je-original", due_date="2026-08-31")
  CREDIT_NOTE = invoice(-50000, id="credit-note", customer_id="cust-a", journal_entry_id="je-credit-note", due_date="2026-08-15")
  OPEN = invoice(20000, id="open", customer_id="cust-b", journal_entry_id="je-open", due_date="2026-09-30")

  async def test_the_pair_nets_to_nothing(self, books: Books) -> None:
    assert figures(await reconcile(books, [self.ORIGINAL, self.CREDIT_NOTE, self.OPEN], 20000)) == (20000, 20000, 0, True)

  async def test_sums_exactly_what_the_kundreskontra_sums(self, books: Books) -> None:
    result = await reconcile(books, [self.ORIGINAL, self.CREDIT_NOTE, self.OPEN], 20000)
    ledger = await generate_ar_ledger(books.session, books.company_id)
    assert result["ar_ledger_total"] == ledger["total_outstanding"] == 20000

  async def test_a_paid_invoice_credited_afterwards_is_owed_back(self, books: Books) -> None:
    result = await reconcile(books, [{**self.ORIGINAL, "paid_amount": 50000}, self.CREDIT_NOTE], -50000)
    assert figures(result) == (-50000, -50000, 0, True)

  async def test_a_migrated_settled_credit_note_stays_out(self, books: Books) -> None:
    migrated = [{**self.ORIGINAL, "status": "paid", "paid_amount": 50000}, {**self.CREDIT_NOTE, "status": "credited"}]
    assert figures(await reconcile(books, [*migrated, self.OPEN], 20000)) == (20000, 20000, 0, True)


class TestRotRutAwaitingSkatteverket:
  """10 000 invoiced, 3 000 of it a deduction on 1513, the buyer's 7 000 paid. The books hold the plain invoice's 1 250 on 1510
  beside what Skatteverket has not paid out."""

  RUT = invoice(10000, id="inv-rut", paid_amount=7000, deduction_total=3000, deduction_reclaimed_total=0, status="paid")
  PLAIN = invoice(1250, id="inv-plain", deduction_total=0)

  async def test_paid_invoices_with_a_deduction_count_and_a_credited_original_nets(self, books: Books) -> None:
    invoices = [
      self.RUT,
      {**self.PLAIN, "id": "credited", "status": "credited"},
      {**self.PLAIN, "id": "credit-note", "total": -1250},
      {**self.PLAIN, "id": "paid", "status": "paid", "paid_amount": 1250},
    ]
    result = await reconcile(books, invoices, 4250)
    assert (result["ar_ledger_total"], result["is_reconciled"]) == (3000, False)

  async def test_the_deduction_counts_until_the_begaran_is_settled(self, books: Books) -> None:
    assert figures(await reconcile(books, [self.RUT, self.PLAIN], 4250)) == (4250, 4250, 0, True)

  async def test_nothing_counts_once_it_is_settled_in_full(self, books: Books) -> None:
    result = await reconcile(books, [self.RUT, self.PLAIN], 1250, **payout("paid", 3000, "2026-05-10"))
    assert figures(result) == (1250, 1250, 0, True)

  async def test_the_refused_remainder_of_a_partly_paid_begaran_counts(self, books: Books) -> None:
    result = await reconcile(books, [self.RUT, self.PLAIN], 2250, **payout("partially_paid", 2000, "2026-05-10"))
    assert figures(result) == (2250, 2250, 0, True)

  async def test_a_reclaimed_remainder_counts_once_as_the_buyers(self, books: Books) -> None:
    reclaimed = {**self.RUT, "deduction_reclaimed_total": 1000, "status": "partially_paid"}
    result = await reconcile(books, [reclaimed, self.PLAIN], 2250, **payout("partially_paid", 2000, "2026-05-10"))
    assert figures(result) == (2250, 2250, 0, True)

  async def test_a_reclaimed_remainder_the_buyer_paid_counts_nothing(self, books: Books) -> None:
    settled = {**self.RUT, "paid_amount": 8000, "deduction_reclaimed_total": 1000}
    result = await reconcile(books, [settled, self.PLAIN], 1250, **payout("partially_paid", 2000, "2026-05-10"))
    assert figures(result) == (1250, 1250, 0, True)

  async def test_an_invoice_without_a_deduction(self, books: Books) -> None:
    assert figures(await reconcile(books, [self.PLAIN], 1250)) == (1250, 1250, 0, True)


class TestOnTheYearsBalansdag:
  """Year 2025 closes at 500: invoice B, paid in January. Invoice A of 1 000 is dated after the year."""

  INVOICES = [
    invoice(500, id="b", invoice_date="2025-11-01", due_date="2025-12-01", status="paid", paid_amount=500, paid_at="2026-01-10T12:00:00Z"),
    invoice(1000, id="a", invoice_date="2026-01-15", due_date="2026-02-15"),
  ]

  async def past_year(self, books: Books) -> dict[str, Any]:
    year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-11-01", ("1510", 500, 0), ("3001", 0, 500), fiscal_period_id=year)
    await write_rows(books, {"invoices": self.INVOICES, "invoice_payments": [{"invoice_id": "b", "payment_date": "2026-01-10", "amount": 500}]})
    return await generate_ar_reconciliation(books.session, books.company_id, year)

  async def test_reads_the_invoices_open_on_the_last_day_of_a_past_year(self, books: Books) -> None:
    result = await self.past_year(books)
    assert result["as_of_date"] == "2025-12-31"
    assert figures(result) == (500, 500, 0, True)

  async def test_is_the_figure_the_ledger_shows_for_that_day(self, books: Books) -> None:
    result = await self.past_year(books)
    ledger = await generate_ar_ledger(books.session, books.company_id, "2025-12-31")
    assert result["ar_ledger_total"] == ledger["total_outstanding"] == 500

  async def test_reads_the_live_register_while_the_year_runs(self, books: Books) -> None:
    result = await reconcile(books, [invoice(1000, due_date="2027-01-31")], 1000)
    assert result["as_of_date"] is None
    assert (result["ar_ledger_total"], result["is_reconciled"]) == (1000, True)


class TestClosingBalanceOf:
  """Port of closing-balance-of.test.ts: the UB as the balance sheet reads it (crm#1296)."""

  OPENING = (("1510", 12000, 0), ("1930", 21000, 0), ("2440", 0, 8000), ("2081", 0, 25000))

  async def year(self, books: Books, *accounts: str) -> Any:
    await books.verifikat("2026-02-10", ("1510", 12500, 0), ("3001", 0, 12500))
    await books.verifikat("2026-02-20", ("5010", 10000, 0), ("2440", 0, 10000))
    await books.verifikat("2026-03-05", ("1930", 12000, 0), ("1510", 0, 12000))
    return await closing_balance_of(books.session, books.company_id, books.period_id, accounts)

  async def linked_opening(self, books: Books) -> None:
    entry = await books.verifikat("2026-01-01", *self.OPENING, source_type="opening_balance", voucher_series="IB")
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS uuid) WHERE id = :p"), {"e": entry, "p": books.period_id})

  async def test_counts_a_linked_ib_verifikat_in_the_year_once(self, books: Books) -> None:
    await self.linked_opening(books)
    assert await self.year(books, "1510") == 12500

  async def test_carries_an_ib_from_earlier_years_verifikat(self, books: Books) -> None:
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-12-31", *self.OPENING, source_type="import", fiscal_period_id=last_year)
    assert await self.year(books, "1510") == 12500

  async def test_a_first_year_without_any_ib_is_its_own_lines(self, books: Books) -> None:
    assert await self.year(books, "1510") == 500

  async def test_sums_the_accounts_asked_for_debit_minus_credit(self, books: Books) -> None:
    await self.linked_opening(books)
    assert await self.year(books, "1510", "1513") == 12500
    assert await closing_balance_of(books.session, books.company_id, books.period_id, ["2440"]) == -18000
