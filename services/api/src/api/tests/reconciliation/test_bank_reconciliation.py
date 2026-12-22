"""src/lib/reconciliation/__tests__/bank-reconciliation.test.ts, part 1: the pure functions (ledgerLineAmountIn,
scopeTransactionsToAccount, tryReconcileTransaction, isUnlinkableBankLink, openAmountByEntry). The database-backed
suites are in test_bank_reconciliation_flows.py.

scopeTransactionsToAccount built PostgREST filters (an eq and a flat two-term or); the port returns the SQL condition,
so its shape is asserted on the text and, for the NULL fallback, on real rows."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.reconciliation.bank_reconciliation import (
  is_unlinkable_bank_link,
  ledger_line_amount_in,
  open_amount_by_entry,
  scope_transactions_to_account,
  try_reconcile_transaction,
)
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.rows import cash_account, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def make_transaction(**overrides: Any) -> dict[str, Any]:
  """tests/helpers makeTransaction: a booked-nothing SEK row."""
  return {
    "id": f"tx-{uuid4().hex[:6]}",
    "date": "2024-06-15",
    "description": "Test transaction",
    "amount": -100,
    "currency": "SEK",
    "reference": None,
    "journal_entry_id": None,
    "cash_account_id": None,
    "is_ignored": False,
    **overrides,
  }


def make_gl_line(**overrides: Any) -> dict[str, Any]:
  return {
    "line_id": f"line-{uuid4().hex[:6]}",
    "journal_entry_id": f"je-{uuid4().hex[:6]}",
    "debit_amount": 0,
    "credit_amount": 0,
    "line_description": None,
    "entry_date": "2024-06-15",
    "voucher_number": 1,
    "voucher_series": "A",
    "entry_description": "Test entry",
    "source_type": "import",
    **overrides,
  }


# ── ledgerLineAmountIn: "this ledger line's amount, in the currency the account is reconciled in" ──────────────────


class TestLedgerLineAmountIn:
  def test_nets_debit_against_credit_on_sek_ignoring_the_currency_label(self) -> None:
    # A EUR supplier invoice paid from a SEK account: the line is labelled EUR, debit_amount is SEK.
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0}, "SEK") == 1150
    assert ledger_line_amount_in({"debit_amount": 0, "credit_amount": 1150}, "SEK") == -1150
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 100}, "SEK") == 1150

  def test_never_returns_none_on_sek(self) -> None:
    # The 95% path always has an answer.
    assert ledger_line_amount_in({"debit_amount": None, "credit_amount": None}, "SEK") == 0
    assert ledger_line_amount_in({"debit_amount": "250.50", "credit_amount": "0"}, "SEK") == Decimal("250.5")

  def test_returns_the_foreign_amount_not_the_sek_figure_on_a_foreign_account(self) -> None:
    # 100 EUR booked at 11.50: debit_amount is the 1150 SEK conversion.
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 100}, "EUR") == 100
    assert ledger_line_amount_in({"debit_amount": 0, "credit_amount": 1150, "currency": "EUR", "amount_in_currency": 100}, "EUR") == -100

  def test_takes_direction_from_the_debit_credit_side_magnitude_from_amount_in_currency(self) -> None:
    # A negatively-signed amount_in_currency must not apply the sign twice.
    assert ledger_line_amount_in({"debit_amount": 0, "credit_amount": 1150, "currency": "EUR", "amount_in_currency": -100}, "EUR") == -100

  def test_returns_none_never_the_sek_figure_when_the_line_carries_no_amount_in_that_currency(self) -> None:
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0}, "EUR") is None
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0, "currency": "SEK"}, "EUR") is None
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0, "currency": "EUR", "amount_in_currency": None}, "EUR") is None
    # Wrong label: a USD line on a EUR account carries no EUR amount.
    assert ledger_line_amount_in({"debit_amount": 1150, "credit_amount": 0, "currency": "USD", "amount_in_currency": 110}, "EUR") is None


# ── scopeTransactionsToAccount: the per-account query filter ────────────────────────────────────────────────────────


class TestScopeTransactionsToAccount:
  @pytest.mark.asyncio
  async def test_scopes_by_currency_and_this_account_or_legacy_null_using_a_flat_two_term_or(self, session: AsyncSession, tenant: Seeded) -> None:
    account = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    other = await cash_account(session, tenant.company_id, "1931")
    own = await transaction(session, tenant, 1, cash_account_id=account)
    legacy = await transaction(session, tenant, 2)
    await transaction(session, tenant, 3, cash_account_id=other)
    await transaction(session, tenant, 4, currency="EUR")
    await transaction(session, tenant, 5, currency="EUR", cash_account_id=account)

    sql, params = scope_transactions_to_account(str(account), "SEK")

    # Currency is constrained on the bound branch too (a cash account has one currency).
    assert sql == "(currency = :scope_currency AND (cash_account_id = CAST(:scope_cash_account_id AS uuid) OR cash_account_id IS NULL))"
    assert params == {"scope_currency": "SEK", "scope_cash_account_id": str(account)}
    # The old nested and(cash_account_id.is.null, currency.eq.X) returned ZERO rows mid-backfill: the NULL rows come back.
    found = (await session.execute(text(f"SELECT id FROM transactions WHERE company_id = :c AND {sql}"), {"c": tenant.company_id, **params})).scalars().all()
    assert sorted(map(str, found)) == sorted([str(own), str(legacy)])

  def test_scopes_strictly_to_the_account_no_null_fallback_when_include_unassigned_is_false(self) -> None:
    # The non-primary account case: a 1931 savings account must NOT pull in the company's unassigned NULL rows.
    account = "22222222-2222-2222-2222-222222222222"
    sql, params = scope_transactions_to_account(account, "SEK", False)
    assert sql == "(currency = :scope_currency AND cash_account_id = CAST(:scope_cash_account_id AS uuid))"
    assert params == {"scope_currency": "SEK", "scope_cash_account_id": account}
    assert " OR " not in sql

  def test_falls_back_to_a_pure_currency_filter_when_no_cash_account_id_is_given(self) -> None:
    assert scope_transactions_to_account(None, "EUR") == ("(currency = :scope_currency)", {"scope_currency": "EUR"})

  def test_rejects_a_non_iso_currency(self) -> None:
    # The PostgREST filter-injection guard, kept.
    with pytest.raises(ValueError):
      scope_transactions_to_account(None, "SEK; drop")

  def test_rejects_a_non_uuid_cash_account_id(self) -> None:
    with pytest.raises(ValueError):
      scope_transactions_to_account("not-a-uuid", "SEK")


# ── tryReconcileTransaction: in-memory matching ─────────────────────────────────────────────────────────────────────


def method_of(tx: dict[str, Any], lines: list[dict[str, Any]], currency: str = "SEK") -> tuple[str, float] | None:
  match = try_reconcile_transaction(tx, lines, currency)
  return None if match is None else (match.method, match.confidence)


class TestTryReconcileTransaction:
  # Pass 1: exact amount + exact date.
  def test_matches_income_transaction_with_exact_amount_and_date(self) -> None:
    # Debit on 1930.
    tx = make_transaction(amount=5000, date="2024-06-15")
    assert method_of(tx, [make_gl_line(debit_amount=5000, entry_date="2024-06-15")]) == ("auto_exact", 0.95)

  def test_matches_expense_transaction_with_exact_amount_and_date(self) -> None:
    # Credit on 1930.
    tx = make_transaction(amount=-1200, date="2024-06-15")
    assert method_of(tx, [make_gl_line(credit_amount=1200, entry_date="2024-06-15")]) == ("auto_exact", 0.95)

  # Pass 2: exact amount + OCR/reference match (within ±90 days).
  def test_matches_on_exact_amount_with_ocr_reference_match_within_90_days(self) -> None:
    tx = make_transaction(amount=3500, date="2024-06-20", reference="12345678")
    line = make_gl_line(debit_amount=3500, entry_date="2024-06-10", entry_description="Payment ref 12345678")
    assert method_of(tx, [line]) == ("auto_reference", 0.90)

  def test_does_not_match_recurring_charge_across_years_on_description_alone(self) -> None:
    # A 2026 monthly bank fee was reconciled to a 2024 SIE voucher because description + amount collided.
    tx = make_transaction(amount=-149, date="2026-01-31", description="Månadsavgift Baspaket", reference=None)
    line = make_gl_line(credit_amount=149, entry_date="2024-03-31", entry_description="Bankavgifter Månadsavgift Baspaket")
    assert method_of(tx, [line]) is None

  def test_does_not_match_on_ocr_reference_when_dates_are_more_than_90_days_apart(self) -> None:
    tx = make_transaction(amount=3500, date="2026-06-20", reference="12345678")
    line = make_gl_line(debit_amount=3500, entry_date="2024-06-10", entry_description="Payment ref 12345678")
    assert method_of(tx, [line]) is None

  # Pass 3: exact amount + date within ±3 days.
  def test_matches_on_exact_amount_within_3_day_date_range(self) -> None:
    tx = make_transaction(amount=750, date="2024-06-17")
    assert method_of(tx, [make_gl_line(debit_amount=750, entry_date="2024-06-15")]) == ("auto_date_range", 0.85)

  def test_does_not_match_when_date_difference_exceeds_3_days(self) -> None:
    tx = make_transaction(amount=750, date="2024-06-20")
    assert method_of(tx, [make_gl_line(debit_amount=750, entry_date="2024-06-15")]) is None

  # Pass 4: fuzzy amount (±0.01) + exact date.
  def test_matches_on_fuzzy_amount_with_exact_date(self) -> None:
    tx = make_transaction(amount=-999.99, date="2024-06-15")
    assert method_of(tx, [make_gl_line(credit_amount=1000, entry_date="2024-06-15")]) == ("auto_fuzzy", 0.75)

  def test_does_not_match_when_fuzzy_amount_exceeds_0_01_tolerance(self) -> None:
    tx = make_transaction(amount=-999.98, date="2024-06-15")
    assert method_of(tx, [make_gl_line(credit_amount=1000, entry_date="2024-06-15")]) is None

  # Direction mismatch.
  def test_rejects_income_transaction_against_credit_line(self) -> None:
    tx = make_transaction(amount=1000, date="2024-06-15")
    assert method_of(tx, [make_gl_line(credit_amount=1000, entry_date="2024-06-15")]) is None

  def test_rejects_expense_transaction_against_debit_line(self) -> None:
    tx = make_transaction(amount=-500, date="2024-06-15")
    assert method_of(tx, [make_gl_line(debit_amount=500, entry_date="2024-06-15")]) is None

  # Non-SEK transactions.
  def test_skips_non_sek_transactions(self) -> None:
    tx = make_transaction(amount=100, date="2024-06-15", currency="EUR")
    assert method_of(tx, [make_gl_line(debit_amount=100, entry_date="2024-06-15")]) is None

  def test_does_not_match_a_foreign_bank_row_to_a_same_magnitude_sek_ledger_leg(self) -> None:
    # The currency gates BOTH sides: 100 kr on the same date is the same number in the wrong unit.
    tx = make_transaction(amount=100, date="2024-06-15", currency="EUR")
    assert method_of(tx, [make_gl_line(debit_amount=100, entry_date="2024-06-15", currency="SEK")], "EUR") is None

  def test_matches_a_eur_bank_row_against_the_eur_amount_recorded_on_the_ledger_line(self) -> None:
    # 100 EUR at 11.50: the ledger columns hold the 1150 SEK conversion.
    tx = make_transaction(amount=100, date="2024-06-15", currency="EUR")
    line = make_gl_line(debit_amount=1150, entry_date="2024-06-15", currency="EUR", amount_in_currency=100)
    match = method_of(tx, [line], "EUR")
    assert match is not None
    assert match[0] == "auto_exact"

  def test_still_matches_a_sek_payment_of_a_eur_invoice_on_the_sek_account(self) -> None:
    # The label is not the unit: the line is labelled EUR while debit_amount is SEK.
    tx = make_transaction(amount=1150, date="2024-06-15")
    line = make_gl_line(debit_amount=1150, entry_date="2024-06-15", currency="EUR", amount_in_currency=100)
    match = method_of(tx, [line])
    assert match is not None
    assert match[0] == "auto_exact"

  def test_returns_none_for_empty_gl_line_pool(self) -> None:
    assert method_of(make_transaction(amount=100, date="2024-06-15"), []) is None

  def test_prefers_exact_match_over_date_range_match(self) -> None:
    tx = make_transaction(amount=1000, date="2024-06-15")
    exact = make_gl_line(line_id="exact", debit_amount=1000, entry_date="2024-06-15")
    in_range = make_gl_line(line_id="range", debit_amount=1000, entry_date="2024-06-14")
    match = try_reconcile_transaction(tx, [in_range, exact])
    assert match is not None
    assert (match.gl_line["line_id"], match.method) == ("exact", "auto_exact")

  def test_each_gl_line_can_only_match_once_in_a_pool(self) -> None:
    # Each transaction matches the single line on its own; the batch (greedy) run assigns it once
    # (TestRunReconciliation in test_bank_reconciliation_flows.py).
    line = make_gl_line(debit_amount=1000, entry_date="2024-06-15")
    assert try_reconcile_transaction(make_transaction(id="tx-1", amount=1000, date="2024-06-15"), [line]) is not None
    assert try_reconcile_transaction(make_transaction(id="tx-2", amount=1000, date="2024-06-15"), [line]) is not None


# ── isUnlinkableBankLink ────────────────────────────────────────────────────────────────────────────────────────────


def test_is_unlinkable_bank_link_a_link_records_its_method_a_booking_from_the_row_has_none() -> None:
  assert is_unlinkable_bank_link({"reconciliation_method": "manual"}) is True
  assert is_unlinkable_bank_link({"reconciliation_method": "auto_exact"}) is True
  assert is_unlinkable_bank_link({"reconciliation_method": None}) is False
  assert is_unlinkable_bank_link({}) is False


# ── openAmountByEntry ───────────────────────────────────────────────────────────────────────────────────────────────


class TestOpenAmountByEntry:
  def test_nets_several_lines_of_one_verifikat_and_keeps_verifikat_apart(self) -> None:
    lines = [
      make_gl_line(journal_entry_id="e-1", debit_amount=100),
      make_gl_line(journal_entry_id="e-1", credit_amount=30),
      make_gl_line(journal_entry_id="e-2", credit_amount=Decimal("45.5")),
    ]
    assert list(open_amount_by_entry(lines, "SEK").items()) == [("e-1", 70), ("e-2", Decimal("-45.5"))]

  def test_uses_the_remainder_of_a_partially_allocated_verifikat_instead_of_its_lines(self) -> None:
    lines = [
      make_gl_line(journal_entry_id="e-part", credit_amount=2000, remaining_amount="-1750.00"),
      make_gl_line(journal_entry_id="e-part", credit_amount=500, remaining_amount="-1750.00"),
    ]
    assert open_amount_by_entry(lines, "SEK")["e-part"] == -1750

  def test_stays_none_on_a_foreign_account_whose_lines_carry_no_amount_in_its_currency(self) -> None:
    assert open_amount_by_entry([make_gl_line(journal_entry_id="e-1", debit_amount=100)], "EUR") == {"e-1": None}
