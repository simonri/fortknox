"""Port of src/lib/reports/__tests__/reskontra-payments.test.ts: what an invoice owed on a past day."""

from decimal import Decimal
from typing import Any

import pytest
from api.reports.reskontra_payments import PaymentsAsOf, outstanding_as_of, payments_as_of_from_facts, resolve_outstanding_as_of

AS_OF = "2026-12-31"
TOTAL = Decimal(1_000)


def payments(paid_through: dict[str, int | None] | None = None, *credited_after: str) -> PaymentsAsOf:
  """Invoices with payment rows, and what those by the date sum to (None: every row came later)."""
  rows = paid_through or {}
  paid = {invoice: Decimal(amount) for invoice, amount in rows.items() if amount is not None}
  return PaymentsAsOf(paid, set(rows), frozenset(credited_after) if credited_after else None)


def owed(history: PaymentsAsOf, *, paid_at: str | None = None, live: int = 0) -> tuple[Any, str]:
  resolved = resolve_outstanding_as_of({"id": "a", "paid_at": paid_at}, TOTAL, Decimal(live), history, AS_OF)
  return resolved["outstanding"], resolved["basis"]


class TestResolveOutstandingAsOf:
  def test_reads_payment_rows_first_including_rows_that_all_came_after_the_date(self) -> None:
    assert owed(payments({"a": 400})) == (600, "payment_rows")
    # Rows exist but none by the date: the whole total was open, whatever the live state or paid_at say.
    assert owed(payments({"a": None}), paid_at="2026-06-01") == (1_000, "payment_rows")

  def test_dates_a_row_less_settlement_by_paid_at(self) -> None:
    assert owed(payments(), paid_at="2026-12-31T22:00:00Z") == (0, "paid_at")
    assert owed(payments(), paid_at="2027-01-02T08:00:00Z") == (1_000, "paid_at")

  def test_names_the_live_state_as_an_assumption_when_nothing_dates_the_settlement(self) -> None:
    assert owed(payments(), live=250) == (250, "assumed")

  def test_reopens_an_invoice_a_later_kreditfaktura_credited_after_rows_and_paid_at(self) -> None:
    # The live state (0: the credit is already applied) is not the state on the day.
    assert owed(payments({}, "a")) == (1_000, "credit_note")
    assert owed(payments({"a": 400}, "a")) == (600, "payment_rows")
    assert owed(payments({}, "a"), paid_at="2026-11-30") == (0, "paid_at")
    # Callers that do not read credit notes are unchanged.
    assert owed(payments()) == (0, "assumed")

  @pytest.mark.parametrize(("paid_at", "rows"), [(None, {"a": 400}), ("2027-01-02", {}), (None, {})])
  def test_stays_the_rule_outstanding_as_of_applies(self, paid_at: str | None, rows: dict[str, int | None]) -> None:
    alone = outstanding_as_of({"id": "a", "paid_at": paid_at}, TOTAL, Decimal(250), payments(rows), AS_OF)
    assert alone == owed(payments(rows), paid_at=paid_at, live=250)[0]


def facts(invoice: str, amounts: list[Any] | None, *, has_rows: bool = True) -> dict[str, Any]:
  return {"id": invoice, "has_payment_rows": has_rows, "payment_amounts": amounts}


class TestPaymentsAsOfFromFacts:
  def test_sums_the_dated_amounts_per_invoice_rounding_as_it_adds(self) -> None:
    # Thousandths round one by one: 33.33, 66.66, 99.99, not 99.999 rounded once.
    made = payments_as_of_from_facts([facts("a", [Decimal("33.333")] * 3), facts("b", ["400.50", Decimal("99.5")])])
    assert made.paid_through == {"a": Decimal("99.99"), "b": 500}
    assert made.has_rows == {"a", "b"}

  def test_an_invoice_whose_rows_all_came_later_has_rows_and_is_paid_through_nothing(self) -> None:
    made = payments_as_of_from_facts([facts("a", [])])
    assert (made.has_rows, made.paid_through) == ({"a"}, {})
    assert outstanding_as_of({"id": "a", "paid_at": "2026-06-01"}, TOTAL, Decimal(0), made, AS_OF) == 1_000

  def test_leaves_out_an_invoice_without_payment_rows_so_its_paid_at_decides(self) -> None:
    made = payments_as_of_from_facts([facts("a", None, has_rows=False)])
    assert (made.has_rows, made.paid_through) == (set(), {})
