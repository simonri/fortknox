"""Ports of src/lib/invoices/__tests__/duplicate-payment-detection.test.ts (46) and explaining-voucher-sets.test.ts (11):
the 1:1 duplicate-voucher detector, the explaining-set detector and its batch form (api.invoices.duplicate_payment_detection).

The TS mock answered each query with its queued rows. Here every verifikat is a posted journal entry of the company
(its bank leg plus a counter line, written with trigger enforcement off as the banking suites do), every link anchor a
real row, and the ids the TS named ('je-1', 'A57') are uuids kept in a name map. A queued `{ error }` is a table the
query cannot read (renamed inside the test's transaction). The TS's `from` call assertions read the SQL the session
sent: the SELECTs on the tables below, in order, with their bound values. The batch form's RPC mock is the ported
get_unexplained_bank_legs, spied on.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import duplicate_payment_detection
from api.invoices.duplicate_payment_detection import (
  detect_duplicate_payment_voucher,
  detect_explaining_voucher_set,
  detect_explaining_voucher_set_for_transaction,
  detect_explaining_voucher_sets,
)
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.unexplained_bank_legs import get_unexplained_bank_legs
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_TABLES = (
  "journal_entry_lines",
  "journal_entries",
  "invoice_payments",
  "supplier_invoice_payments",
  "supplier_invoices",
  "transaction_voucher_links",
  "transactions",
  "cash_accounts",
)


def uid(n: int) -> str:
  """A uuid whose text order is n's order (the TS's 'tx-a' < 'tx-b')."""
  return f"00000000-0000-4000-8000-{n:012d}"


class Reads:
  """The TS mock's `supabase.from` calls: each SELECT the detector sent, as (table, bound values)."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, list[Any]]] = []

  @property
  def tables(self) -> list[str]:
    return [table for table, _ in self.calls]

  def params(self, table: str) -> list[Any]:
    return [value for t, values in self.calls if t == table for value in values]


@asynccontextmanager
async def reads(session: AsyncSession) -> AsyncIterator[Reads]:
  seen = Reads()
  engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.get_bind().sync_engine  # type: ignore[union-attr]

  def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
    if not statement.lstrip().upper().startswith("SELECT"):
      return
    head = statement.split(" WHERE ", 1)[0]
    table = next((t for t in _TABLES if f"FROM {t}" in head), None)
    if table is None:
      return
    values = list(parameters.values()) if isinstance(parameters, dict) else list(parameters or ())
    seen.calls.append((table, values))

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_cursor_execute", record)


class Ledger:
  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period = period
    self.ids: dict[str, str] = {}
    self.names: dict[str, str] = {}
    self.voucher = 900

  def id(self, name: str) -> str:
    if name not in self.ids:
      self.ids[name] = str(uuid4())
      self.names[self.ids[name]] = name
    return self.ids[name]

  def name(self, entry_id: str) -> str:
    return self.names[entry_id]

  async def voucher_entry(
    self,
    name: str,
    *,
    date_: str,
    debit: Any = 0,
    credit: Any = 0,
    account: str = "1930",
    label: str | None = None,
    source_type: str | None = "manual",
    description: str | None = None,
    extra_legs: Sequence[tuple[str, Any, Any]] = (),
  ) -> str:
    """One posted verifikat: the bank leg (debit or credit on `account`) and its counter line."""
    if label is None:
      self.voucher += 1
      series, number = "A", self.voucher
    else:
      series, number = label[0], int(label[1:]) if label[1:].isdigit() else 1
    legs: list[tuple[str, Any, Any]] = [(account, Decimal(str(debit)), Decimal(str(credit))), *extra_legs]
    total_debit = sum(Decimal(str(d)) for _, d, _ in legs)
    total_credit = sum(Decimal(str(c)) for _, _, c in legs)
    if total_debit > total_credit:
      legs.append(("3001", 0, total_debit - total_credit))
    elif total_credit > total_debit:
      legs.append(("4010", total_credit - total_debit, 0))
    async with replica(self.session):
      entry_id, _ = await insert_entry(
        self.session,
        self.company,
        self.user.id,
        self.period,
        legs,
        entry_date=date.fromisoformat(date_),
        voucher_number=number,
        voucher_series=series,
        source_type=source_type or "manual",
        description=description if description is not None else f"Voucher {name}",
      )
      if source_type is None:
        await self.session.execute(text("UPDATE journal_entries SET source_type = NULL WHERE id = :id"), {"id": entry_id})
    self.ids[name] = str(entry_id)
    self.names[str(entry_id)] = name
    return str(entry_id)

  async def invoice_payment(self, entry: str, transaction_id: str | None) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, transaction_id, journal_entry_id)
          VALUES (:u, :c, :inv, DATE '2026-05-15', 100, :t, :je)
        """),
        {"u": self.user.id, "c": self.company, "inv": uuid4(), "t": UUID(transaction_id) if transaction_id else None, "je": UUID(self.ids[entry])},
      )

  async def supplier_payment(self, entry: str, transaction_id: str | None) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id, journal_entry_id)
          VALUES (:u, :c, :inv, DATE '2026-07-31', 100, 'SEK', :t, :je)
        """),
        {"u": self.user.id, "c": self.company, "inv": uuid4(), "t": UUID(transaction_id) if transaction_id else None, "je": UUID(self.ids[entry])},
      )

  async def transaction(self, transaction_id: str, *, entry: str | None = None, **columns: Any) -> str:
    async with replica(self.session):
      await insert_transaction(
        self.session,
        self.company,
        self.user.id,
        id=UUID(transaction_id),
        journal_entry_id=UUID(self.ids[entry]) if entry else None,
        **columns,
      )
    return transaction_id

  async def junction(self, entry: str) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, 100, 'bank_line')
        """),
        {"u": self.user.id, "c": self.company, "t": uuid4(), "je": UUID(self.ids[entry])},
      )


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, company: UUID, user: User) -> Ledger:
  period = await insert_period(session, company, user.id)
  # The verifikat here skip the triggers that keep the ledger index, so the reads go through the journal.
  await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": company})
  return Ledger(session, company, user, period)


# ── detectDuplicatePaymentVoucher ──


def one(ledger: Ledger, **over: Any) -> dict[str, Any]:
  return {
    "companyId": str(ledger.company),
    "transactionId": uid(1),
    "transactionDate": "2026-05-15",
    "transactionAmount": 1000,
    "transactionCurrency": "SEK",
    **over,
  }


class TestDetectDuplicatePaymentVoucher:
  async def test_returns_null_when_transaction_amount_is_0(self, session: AsyncSession, ledger: Ledger) -> None:
    assert await detect_duplicate_payment_voucher(session, one(ledger, transactionAmount=0)) is None

  async def test_returns_null_when_transaction_date_is_invalid(self, session: AsyncSession, ledger: Ledger) -> None:
    assert await detect_duplicate_payment_voucher(session, one(ledger, transactionDate="not-a-date")) is None

  async def test_returns_null_when_no_lines_are_found(self, session: AsyncSession, ledger: Ledger) -> None:
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_returns_the_candidate_when_an_unlinked_manual_je_matches_exactly_on_the_same_date(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-1", date_="2026-05-15", debit=1000, label="A12")
    result = await detect_duplicate_payment_voucher(session, one(ledger))
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["bank_account_number"] == "1930"
    assert result["reason"] == "exact_amount_same_date"
    assert result["amount"] == 1000

  async def test_drives_the_scan_from_journal_entries_and_reattaches_the_parent_under_journal_entry(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-shape", date_="2026-05-15", debit=1000, label="A12", description="Manuell inbetalning")
    async with reads(session) as seen:
      result = await detect_duplicate_payment_voucher(session, one(ledger))
    assert seen.tables[0] == "journal_entries"
    assert seen.tables[1] == "journal_entry_lines"
    assert result == {
      "journal_entry_id": je,
      "voucher_label": "A12",
      "entry_date": "2026-05-15",
      "description": "Manuell inbetalning",
      "amount": 1000,
      "bank_account_number": "1930",
      "reason": "exact_amount_same_date",
      "amount_verified": True,
      "unverified_reason": None,
    }

  async def test_returns_within_window_reason_when_je_date_is_close_but_not_equal(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-2", date_="2026-05-12", debit=500, label="A5")
    result = await detect_duplicate_payment_voucher(session, one(ledger, transactionAmount=500))
    assert result is not None
    assert result["reason"] == "exact_amount_within_window"

  async def test_excludes_jes_that_are_already_linked_via_invoice_payments(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-3", date_="2026-05-15", debit=1000)
    await ledger.invoice_payment("je-3", uid(99))
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_still_flags_a_voucher_whose_payment_row_carries_no_bank_transaction_manual_settlement(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-manual", date_="2026-05-15", debit=1000)
    await ledger.invoice_payment("je-manual", None)
    result = await detect_duplicate_payment_voucher(session, one(ledger))
    assert result is not None and result["journal_entry_id"] == je

  async def test_excludes_jes_already_linked_from_another_transaction(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-4", date_="2026-05-15", debit=1000)
    await ledger.transaction(uid(2), entry="je-4", tx_date=date(2026, 5, 1), amount=999)
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_flags_a_voucher_linked_to_this_rows_twin_a_duplicate_import_whose_copy_is_already_booked(self, session: AsyncSession, ledger: Ledger) -> None:
    # The ledger rule keeps a voucher whose linking row is this row's twin: same öre, same currency, date in the window.
    je = await ledger.voucher_entry("je-twin", date_="2026-05-14", debit=1000)
    await ledger.transaction(uid(2), entry="je-twin", tx_date=date(2026, 5, 14), amount=1000)
    result = await detect_duplicate_payment_voucher(session, one(ledger))
    assert result is not None
    assert (result["journal_entry_id"], result["reason"]) == (je, "exact_amount_within_window")

  async def test_excludes_storno_entries(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-storno", date_="2026-05-15", debit=1000, source_type="storno")
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_excludes_correction_entries(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-corr", date_="2026-05-15", debit=1000, source_type="correction")
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_picks_the_same_date_candidate_over_a_within_window_candidate(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-far", date_="2026-05-12", debit=1000, label="A1")
    same = await ledger.voucher_entry("je-same", date_="2026-05-15", debit=1000, label="A2")
    result = await detect_duplicate_payment_voucher(session, one(ledger))
    assert result is not None
    assert result["journal_entry_id"] == same
    assert result["reason"] == "exact_amount_same_date"

  async def test_matches_an_outflow_against_a_credit_on_the_bank_account_never_against_a_debit(self, session: AsyncSession, ledger: Ledger) -> None:
    # Money out is a credit on the bank account.
    je = await ledger.voucher_entry("je-out", date_="2026-05-15", credit=250)
    result = await detect_duplicate_payment_voucher(session, one(ledger, transactionAmount=-250))
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount"] == 250

  async def test_does_not_take_a_receipt_voucher_bank_debit_for_an_outflow_of_the_same_amount(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-in", date_="2026-05-15", debit=250)
    assert await detect_duplicate_payment_voucher(session, one(ledger, transactionAmount=-250)) is None

  async def test_skips_lines_whose_amount_differs_by_more_than_0_01(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-off", date_="2026-05-15", debit=1001)
    assert await detect_duplicate_payment_voucher(session, one(ledger)) is None

  async def test_ignores_the_caller_transaction_even_if_it_carries_a_journal_entry_id_link(self, session: AsyncSession, ledger: Ledger) -> None:
    # The TS queues the caller's link as the answer of the invoice_payments read, where a row without a bank
    # transaction settles nothing.
    je = await ledger.voucher_entry("je-caller", date_="2026-05-15", debit=1000)
    await ledger.invoice_payment("je-caller", None)
    result = await detect_duplicate_payment_voucher(session, one(ledger, transactionId=uid(3)))
    assert result is not None
    assert result["journal_entry_id"] == je

  async def test_a_voucher_the_caller_row_itself_links_is_reconciled_not_a_duplicate(self, session: AsyncSession, ledger: Ledger) -> None:
    # The ledger detector's own rule: the row is never its own twin, and its link counts like any other.
    await ledger.voucher_entry("je-caller", date_="2026-05-15", debit=1000)
    caller = await ledger.transaction(uid(3), entry="je-caller")
    assert await detect_duplicate_payment_voucher(session, one(ledger, transactionId=caller)) is None

  # ── FX: the bank line may be foreign, the 19xx debit is always SEK ──

  async def test_flags_a_foreign_receipt_against_the_sek_voucher_its_own_booking_produced(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-fx", date_="2026-05-15", debit=1150, label="A9")
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=100, transactionCurrency="EUR", transactionAmountSek=1150, transactionExchangeRate=11.5)
    )
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount"] == 1150
    assert result["amount_verified"] is True
    assert result["unverified_reason"] is None

  async def test_converts_via_exchange_rate_when_amount_sek_was_never_stored(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-rate", date_="2026-05-15", debit=1150)
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=100, transactionCurrency="EUR", transactionAmountSek=None, transactionExchangeRate=11.5)
    )
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is True

  async def test_does_not_flag_a_eur_line_against_an_unrelated_same_magnitude_sek_voucher(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-coincidence", date_="2026-05-15", debit=1000)
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=1000, transactionCurrency="EUR", transactionAmountSek=11500, transactionExchangeRate=11.5)
    )
    assert result is None

  async def test_warns_rather_than_passing_when_a_foreign_line_carries_no_rate(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-unverifiable", date_="2026-05-15", debit=1150)
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=100, transactionCurrency="EUR", transactionAmountSek=None, transactionExchangeRate=None)
    )
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is False
    assert result["unverified_reason"] == "transaction_missing_sek_value"
    # The amount test never ran, so the reason must not claim an amount match.
    assert result["reason"] == "date_window_only"
    # The leg's SEK figure, never the bank line's foreign 100.
    assert result["amount"] == 1150

  async def test_returns_null_a_verified_pass_for_a_rateless_foreign_line_with_no_19xx_debit_in_the_window(self, session: AsyncSession, ledger: Ledger) -> None:
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=100, transactionCurrency="EUR", transactionAmountSek=None, transactionExchangeRate=None)
    )
    assert result is None

  async def test_still_excludes_storno_when_the_amount_cannot_be_verified(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-s", date_="2026-05-15", debit=1150, source_type="storno")
    result = await detect_duplicate_payment_voucher(
      session, one(ledger, transactionAmount=100, transactionCurrency="EUR", transactionAmountSek=None, transactionExchangeRate=None)
    )
    assert result is None

  async def test_leaves_a_sek_company_on_exactly_the_old_path_null_currency_sek_default(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-sek", date_="2026-05-15", debit=1000)
    result = await detect_duplicate_payment_voucher(session, one(ledger, transactionCurrency=None))
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is True


class TestSupplierMatchReading:
  """The supplier match reading (skipClaimed, accounted#58): two supplier invoices of 1500 kr paid from two bank rows
  five days apart, no provider ids on either row, and E8 pays the first invoice from its own row. The content-only twin
  rule names E8 for the second row; the supplier reading must not, or the second invoice cannot be paid."""

  def outflow(self, ledger: Ledger) -> dict[str, Any]:
    return one(ledger, transactionId=uid(5), transactionDate="2026-04-21", transactionAmount=-1500, bankAccountNumber="1930")

  async def payment_of_first(self, ledger: Ledger, *, linked: bool) -> str:
    je = await ledger.voucher_entry("je-e8", date_="2026-04-16", credit=1500, label="E8", source_type="supplier_invoice_paid")
    if linked:
      await ledger.transaction(uid(4), entry="je-e8", tx_date=date(2026, 4, 16), amount=-1500)
    return je

  async def test_the_customer_reading_keeps_the_twin_rule_the_first_payment_is_named(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await self.payment_of_first(ledger, linked=True)
    result = await detect_duplicate_payment_voucher(session, self.outflow(ledger))
    assert result is not None and result["journal_entry_id"] == je

  async def test_skips_the_payment_of_another_invoice_linked_to_its_own_row_and_books_the_second_invoice(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.payment_of_first(ledger, linked=True)
    async with reads(session) as seen:
      assert await detect_duplicate_payment_voucher(session, self.outflow(ledger), {"skipClaimed": True}) is None
    # E8 was skipped by its bank-row link alone: no claim reads were needed.
    assert "supplier_invoice_payments" not in seen.tables

  async def test_skips_a_mark_paid_payment_of_another_invoice_no_bank_row_behind_it(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.payment_of_first(ledger, linked=False)
    await ledger.supplier_payment("je-e8", None)
    async with reads(session) as seen:
      assert await detect_duplicate_payment_voucher(session, self.outflow(ledger), {"skipClaimed": True}) is None
    assert seen.tables.count("supplier_invoice_payments") == 1
    # One scan, then one without E8.
    assert seen.tables.count("journal_entries") == 2

  async def test_still_names_a_hand_booking_that_no_invoice_and_no_bank_row_claims(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.payment_of_first(ledger, linked=True)
    je = await ledger.voucher_entry("je-hand", date_="2026-04-20", credit=1500, label="A31")
    result = await detect_duplicate_payment_voucher(session, self.outflow(ledger), {"skipClaimed": True})
    assert result is not None
    assert (result["journal_entry_id"], result["voucher_label"], result["amount"]) == (je, "A31", 1500)

  async def test_throws_when_a_claim_read_fails_so_the_door_runs_its_detection_failure_path(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-hand", date_="2026-04-20", credit=1500)
    async with hidden(session, "supplier_invoice_payments"):
      with pytest.raises(RuntimeError, match="voucher claim lookup failed"):
        await detect_duplicate_payment_voucher(session, self.outflow(ledger), {"skipClaimed": True})


class TestScopedToTheRowsSettlementAccount:
  """The 1:1 detector compares the bank row only with vouchers on the account the money landed on: a Stripe charge on
  1686 was refused as a duplicate of a 1930 voucher of the same amount."""

  def charge(self, ledger: Ledger, **over: Any) -> dict[str, Any]:
    return one(ledger, transactionDate="2026-05-15", transactionAmount=1250, **over)

  async def test_a_1686_row_is_not_a_duplicate_of_a_1930_debit_of_the_same_amount(self, session: AsyncSession, ledger: Ledger) -> None:
    stripe = await insert_cash_account(session, ledger.company, ledger_account="1686")
    await ledger.voucher_entry("je-bank", date_="2026-05-12", debit=1250)
    assert await detect_duplicate_payment_voucher(session, self.charge(ledger, cashAccountId=stripe)) is None

  async def test_a_1686_debit_of_the_same_amount_is_a_candidate_for_the_1686_row(self, session: AsyncSession, ledger: Ledger) -> None:
    stripe = await insert_cash_account(session, ledger.company, ledger_account="1686")
    await ledger.voucher_entry("je-bank", date_="2026-05-12", debit=1250)
    je = await ledger.voucher_entry("je-psp", date_="2026-05-15", debit=1250, account="1686")
    result = await detect_duplicate_payment_voucher(session, self.charge(ledger, cashAccountId=stripe))
    assert result is not None
    assert (result["journal_entry_id"], result["bank_account_number"], result["reason"]) == (je, "1686", "exact_amount_same_date")

  async def test_an_explicit_bank_account_number_scopes_the_scan_without_a_lookup(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-bank", date_="2026-05-12", debit=1250)
    async with reads(session) as seen:
      assert await detect_duplicate_payment_voucher(session, self.charge(ledger, bankAccountNumber="1686")) is None
    assert "cash_accounts" not in seen.tables

  async def test_a_row_without_a_cash_account_keeps_the_whole_19xx_range(self, session: AsyncSession, ledger: Ledger) -> None:
    je = await ledger.voucher_entry("je-bank", date_="2026-05-12", debit=1250)
    # A clearing account is outside the legacy range.
    await ledger.voucher_entry("je-psp", date_="2026-05-15", debit=1250, account="1686")
    async with reads(session) as seen:
      result = await detect_duplicate_payment_voucher(session, self.charge(ledger, cashAccountId=None))
    assert result is not None
    assert (result["journal_entry_id"], result["bank_account_number"]) == (je, "1930")
    assert "cash_accounts" not in seen.tables

  async def test_throws_when_the_cash_account_lookup_fails_instead_of_widening_the_scan(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-bank", date_="2026-05-15", debit=1250)
    async with hidden(session, "cash_accounts"), reads(session) as seen:
      with pytest.raises(RuntimeError, match="cash account lookup failed"):
        await detect_duplicate_payment_voucher(session, self.charge(ledger, cashAccountId=uuid4()))
    assert "journal_entries" not in seen.tables


# ── detectExplainingVoucherSet ──


def set_args(ledger: Ledger, **over: Any) -> dict[str, Any]:
  return {
    "companyId": str(ledger.company),
    "transactionId": uid(10),
    "transactionDate": "2026-07-31",
    "transactionCurrency": "SEK",
    **over,
  }


class TestDetectExplainingVoucherSet:
  async def test_explains_a_bankgirot_aggregate_with_the_two_mark_paid_vouchers_that_sum_to_it(self, session: AsyncSession, ledger: Ledger) -> None:
    # 063 and 064 marked paid by hand (A57 + A58), then one 88 250 "BGGIRERING" row. Their payment rows carry no bank
    # transaction.
    await ledger.voucher_entry("A57", date_="2026-07-31", debit=62500, label="A57", source_type="invoice_paid", description="Inbetalning kundfaktura 063")
    await ledger.voucher_entry("A58", date_="2026-07-31", debit=25750, label="A58", source_type="invoice_paid", description="Inbetalning kundfaktura 064")
    await ledger.voucher_entry("A56", date_="2026-07-20", debit=150, label="A56", source_type="bank_transaction")
    await ledger.invoice_payment("A57", None)
    await ledger.invoice_payment("A58", None)

    found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=88250, bankAccountNumber="1930"))

    assert found is not None
    assert sorted(ledger.name(v["journal_entry_id"]) for v in found["vouchers"]) == ["A57", "A58"]
    assert found["total"] == 88250
    assert found["bank_account_number"] == "1930"
    assert found["same_date"] is True
    assert found["vouchers"][0]["voucher_label"] == "A57"

  async def test_scopes_the_scan_to_the_row_settlement_account_and_the_row_direction(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-1", date_="2026-07-31", credit=1185, source_type="invoice_paid")
    async with reads(session) as seen:
      found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=-1185, bankAccountNumber="1930"))
    assert seen.tables[:2] == ["journal_entries", "journal_entry_lines"]
    # Money out: the credit leg is the voucher's bank line.
    assert found is not None
    assert [v["amount"] for v in found["vouchers"]] == [1185]

  async def test_returns_null_when_no_set_of_at_most_four_vouchers_sums_exactly_to_the_row(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("a", date_="2026-07-31", debit=62500, source_type="invoice_paid")
    await ledger.voucher_entry("b", date_="2026-07-31", debit=25000, source_type="invoice_paid")
    assert await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=88250)) is None

  async def test_drops_vouchers_a_bank_transaction_already_explains_through_any_anchor(self, session: AsyncSession, ledger: Ledger) -> None:
    for name in ("via-tx", "via-payment", "via-supplier-payment", "via-junction", "free"):
      await ledger.voucher_entry(name, date_="2026-07-31", debit=100, source_type="invoice_paid")
    await ledger.invoice_payment("via-payment", uid(20))
    await ledger.supplier_payment("via-supplier-payment", uid(20))
    await ledger.transaction(uid(20), entry="via-tx")
    await ledger.junction("via-junction")

    found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=100))

    assert found is not None
    assert [ledger.name(v["journal_entry_id"]) for v in found["vouchers"]] == ["free"]

  async def test_never_sums_storno_correction_or_opening_balance_entries(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("storno", date_="2026-07-31", debit=500, source_type="storno")
    await ledger.voucher_entry("corr", date_="2026-07-31", debit=300, source_type="correction")
    await ledger.voucher_entry("ib", date_="2026-07-31", debit=200, source_type="opening_balance")
    assert await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=1000)) is None

  async def test_returns_null_without_scanning_when_the_row_cannot_be_stated_in_sek(self, session: AsyncSession, ledger: Ledger) -> None:
    async with reads(session) as seen:
      found = await detect_explaining_voucher_set(
        session, set_args(ledger, transactionAmount=1000, transactionCurrency="EUR", transactionAmountSek=None, transactionExchangeRate=None)
      )
    assert found is None
    assert seen.calls == []

  async def test_states_a_foreign_row_in_sek_before_summing(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-eur", date_="2026-07-31", debit=11500, source_type="invoice_paid")
    found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=1000, transactionCurrency="EUR", transactionAmountSek=11500))
    assert found is not None
    assert [ledger.name(v["journal_entry_id"]) for v in found["vouchers"]] == ["je-eur"]
    assert found["total"] == 11500

  async def test_fails_open_null_when_a_link_lookup_resolves_with_an_error_instead_of_throwing(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-1", date_="2026-07-31", debit=1000, source_type="invoice_paid")
    # The transactions lookup fails: PostgREST resolves, it does not throw.
    async with hidden(session, "transactions"):
      found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=1000))
    assert found is None

  async def test_fails_open_null_when_the_ledger_scan_throws(self, session: AsyncSession, ledger: Ledger) -> None:
    async with hidden(session, "journal_entries"):
      found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=1000))
    assert found is None


# ── voucher_label (formatVoucher) ──


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_labels_the_explaining_vouchers_with_format_voucher(session: AsyncSession, ledger: Ledger, batch: bool) -> None:
  # Only all three sum to 700. A series is uppercased and falls back to A; number 0 reads '-' (the column is NOT NULL).
  stored = {"lowercase": ("b", 7), "empty": ("", 8), "zero": ("A", 0)}
  for (name, (series, number)), amount in zip(stored.items(), (100, 200, 400), strict=True):
    entry = await ledger.voucher_entry(name, date_="2026-07-31", debit=amount, source_type="invoice_paid")
    async with replica(session):
      await session.execute(
        text("UPDATE journal_entries SET voucher_series = :s, voucher_number = :n WHERE id = CAST(:id AS uuid)"), {"s": series, "n": number, "id": entry}
      )

  if batch:
    found = (await run(session, ledger, [row(uid(1), "2026-07-31", 700)])).get(uid(1))
  else:
    found = await detect_explaining_voucher_set(session, set_args(ledger, transactionAmount=700, bankAccountNumber="1930"))

  assert found is not None
  assert {ledger.name(v["journal_entry_id"]): v["voucher_label"] for v in found["vouchers"]} == {
    "lowercase": "B7",
    "empty": "A8",
    "zero": "-",
  }


# ── detectExplainingVoucherSetForTransaction ──


class TestDetectExplainingVoucherSetForTransaction:
  async def test_returns_null_for_a_row_that_already_carries_a_pointer_without_scanning(self, session: AsyncSession, ledger: Ledger) -> None:
    await ledger.voucher_entry("je-live", date_="2026-07-31", debit=100)
    tx = await ledger.transaction(uid(30), entry="je-live", amount=100, tx_date=date(2026, 7, 31))
    async with reads(session) as seen:
      found = await detect_explaining_voucher_set_for_transaction(session, str(ledger.company), tx)
    assert found is None
    assert seen.tables == ["transactions"]

  async def test_throws_when_the_cash_account_lookup_errors_instead_of_widening_the_scan_or_answering_no_set(
    self, session: AsyncSession, ledger: Ledger
  ) -> None:
    cash_account = await insert_cash_account(session, ledger.company, ledger_account="1940")
    tx = await ledger.transaction(uid(31), amount=100, tx_date=date(2026, 7, 31), cash_account_id=cash_account)
    async with hidden(session, "cash_accounts"), reads(session) as seen:
      with pytest.raises(RuntimeError, match="cash account lookup failed"):
        await detect_explaining_voucher_set_for_transaction(session, str(ledger.company), tx)
    assert seen.tables == ["transactions", "cash_accounts"]

  async def test_resolves_the_settlement_account_from_the_cash_account_before_scanning(self, session: AsyncSession, ledger: Ledger) -> None:
    cash_account = await insert_cash_account(session, ledger.company, ledger_account="1940")
    tx = await ledger.transaction(uid(32), amount=100, tx_date=date(2026, 7, 31), cash_account_id=cash_account)
    # A 1930 leg of the row's amount: the scan never sees it, it reads 1940 only.
    await ledger.voucher_entry("je-1930", date_="2026-07-31", debit=100, source_type="invoice_paid")
    async with reads(session) as seen:
      found = await detect_explaining_voucher_set_for_transaction(session, str(ledger.company), tx)
    assert found is None
    assert seen.tables[:3] == ["transactions", "cash_accounts", "journal_entries"]
    assert "1940" in seen.params("journal_entry_lines")


# ── detectExplainingVoucherSets (explaining-voucher-sets.test.ts) ──


def row(id_: str, date_: str, amount: Any) -> dict[str, Any]:
  return {"id": id_, "date": date_, "amount": amount, "currency": "SEK"}


async def run(session: AsyncSession, ledger: Ledger, transactions: list[dict[str, Any]]) -> dict[str, Any]:
  return dict(await detect_explaining_voucher_sets(session, {"companyId": str(ledger.company), "bankAccountNumber": "1930", "transactions": transactions}))


class TestDetectExplainingVoucherSets:
  async def leg(self, ledger: Ledger, name: str, date_: str, *, debit: Any = 0, credit: Any = 0, source_type: str | None = "invoice_paid") -> str:
    return await ledger.voucher_entry(name, date_=date_, debit=debit, credit=credit, label=name, source_type=source_type)

  async def test_explains_the_bankgirot_aggregate_with_the_two_mark_paid_vouchers_in_one_scan(
    self, session: AsyncSession, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[tuple[Any, ...]] = []

    async def spy(session: AsyncSession, *args: Any) -> list[dict[str, Any]]:
      calls.append(args)
      return await get_unexplained_bank_legs(session, *args)

    monkeypatch.setattr(duplicate_payment_detection, "get_unexplained_bank_legs", spy)
    await self.leg(ledger, "A57", "2026-07-31", debit=62500)
    await self.leg(ledger, "A58", "2026-07-31", debit=25750)
    await self.leg(ledger, "A56", "2026-07-20", debit=150)

    sets = await run(session, ledger, [row(uid(1), "2026-07-31", 88250), row(uid(2), "2026-07-30", -999)])

    found = sets.get(uid(1))
    assert found is not None
    assert sorted(ledger.name(v["journal_entry_id"]) for v in found["vouchers"]) == ["A57", "A58"]
    assert {k: found["vouchers"][0][k] for k in ("voucher_series", "voucher_number", "voucher_label")} == {
      "voucher_series": "A",
      "voucher_number": 57,
      "voucher_label": "A57",
    }
    assert found["same_date"] is True
    assert found["total"] == 88250
    assert uid(2) not in sets
    # One read for the whole batch, never per row: the union of the rows' ±7-day windows on the account, the rows
    # themselves named.
    assert calls == [(str(ledger.company), "1930", date(2026, 7, 23), date(2026, 8, 7), [uid(1), uid(2)])]

  async def test_returns_nothing_when_no_set_of_vouchers_sums_exactly_to_a_row(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=62500)
    await self.leg(ledger, "A2", "2026-07-31", debit=25000)
    assert await run(session, ledger, [row(uid(1), "2026-07-31", 88250)]) == {}

  async def test_sums_only_legs_in_the_row_direction_and_inside_the_row_window(self, session: AsyncSession, ledger: Ledger) -> None:
    # Right amount, wrong direction (a credit cannot explain money in).
    await self.leg(ledger, "A1", "2026-07-31", credit=62500)
    await self.leg(ledger, "A2", "2026-07-31", debit=25750)
    # Right amount, eight days off: outside this row's ±7-day window even though the batch scan fetched it.
    await self.leg(ledger, "A3", "2026-08-08", debit=62500)
    # Within the window: explains the row together with A2.
    await self.leg(ledger, "A4", "2026-08-06", debit=62500)

    sets = await run(session, ledger, [row(uid(1), "2026-07-31", 88250), row(uid(2), "2026-08-10", 1)])

    found = sets[uid(1)]
    assert sorted(ledger.name(v["journal_entry_id"]) for v in found["vouchers"]) == ["A2", "A4"]
    assert found["same_date"] is False

  async def test_stops_at_four_vouchers_per_set(self, session: AsyncSession, ledger: Ledger) -> None:
    for name, amount in (("A1", 100), ("A2", 200), ("A3", 300), ("A4", 400), ("A5", 5000)):
      await self.leg(ledger, name, "2026-07-31", debit=amount)

    # 6000 needs all five legs; 1000 is exactly the four small ones.
    sets = await run(session, ledger, [row(uid(1), "2026-07-31", 6000), row(uid(2), "2026-07-31", 1000)])

    assert uid(1) not in sets
    assert sorted(ledger.name(v["journal_entry_id"]) for v in sets[uid(2)]["vouchers"]) == ["A1", "A2", "A3", "A4"]

  async def test_lets_a_voucher_explain_at_most_one_row_same_date_claims_first(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=1000)
    await self.leg(ledger, "A2", "2026-07-28", debit=1000)

    # Both rows could take A1; the same-date row gets it, the other re-searches and takes A2.
    early, same = uid(1), uid(2)
    sets = await run(session, ledger, [row(early, "2026-07-29", 1000), row(same, "2026-07-31", 1000)])

    assert [ledger.name(v["journal_entry_id"]) for v in sets[same]["vouchers"]] == ["A1"]
    assert [ledger.name(v["journal_entry_id"]) for v in sets[early]["vouchers"]] == ["A2"]

  async def test_drops_a_voucher_when_nothing_is_left_for_the_second_claim(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=1000)

    sets = await run(session, ledger, [row(uid(1), "2026-07-31", 1000), row(uid(2), "2026-07-31", 1000)])

    assert len(sets) == 1
    assert [ledger.name(v["journal_entry_id"]) for v in sets[uid(1)]["vouchers"]] == ["A1"]

  async def test_searches_only_what_the_read_leaves_unexplained_naming_the_rows_being_explained(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A57", "2026-07-31", debit=62500)
    await self.leg(ledger, "A58", "2026-07-31", debit=25750)
    await self.leg(ledger, "A59", "2026-07-31", debit=25750)
    # A58 is settled by another row; A59 is "linked" only from a row in this batch (a stale pointer the batch is
    # explaining), which does not count.
    await ledger.transaction(uid(9), entry="A58")
    await ledger.transaction(uid(1), entry="A59")

    sets = await run(session, ledger, [row(uid(1), "2026-07-31", 88250)])

    assert sorted(ledger.name(v["journal_entry_id"]) for v in sets[uid(1)]["vouchers"]) == ["A57", "A59"]

  async def test_never_sums_storno_correction_or_opening_balance_entries(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=500, source_type="storno")
    await self.leg(ledger, "A2", "2026-07-31", debit=500, source_type="correction")
    await self.leg(ledger, "A3", "2026-07-31", debit=1000, source_type="opening_balance")

    assert await run(session, ledger, [row(uid(1), "2026-07-31", 1000)]) == {}

  async def test_skips_rows_that_cannot_be_stated_in_sek_or_carry_no_amount_without_scanning_for_them(self, session: AsyncSession, ledger: Ledger) -> None:
    async with reads(session) as seen:
      sets = await detect_explaining_voucher_sets(
        session,
        {
          "companyId": str(ledger.company),
          "bankAccountNumber": "1930",
          "transactions": [
            {"id": uid(1), "date": "2026-07-31", "amount": 100, "currency": "EUR"},
            {"id": uid(2), "date": "2026-07-31", "amount": 0, "currency": "SEK"},
            {"id": uid(3), "date": "not-a-date", "amount": 100, "currency": "SEK"},
          ],
        },
      )
    assert sets == {}
    assert seen.calls == []

  async def test_fails_open_nothing_when_the_read_resolves_with_an_error(self, session: AsyncSession, ledger: Ledger) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=1000)
    async with hidden(session, "transactions"):
      sets = await run(session, ledger, [row(uid(1), "2026-07-31", 1000)])
    assert sets == {}

  async def test_fails_open_nothing_when_the_read_throws(self, session: AsyncSession, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.leg(ledger, "A1", "2026-07-31", debit=1000)

    async def down(*_args: Any) -> list[dict[str, Any]]:
      raise RuntimeError("db down")

    monkeypatch.setattr(duplicate_payment_detection, "get_unexplained_bank_legs", down)
    assert await run(session, ledger, [row(uid(1), "2026-07-31", 1000)]) == {}
