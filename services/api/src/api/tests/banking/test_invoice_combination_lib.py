"""Port of src/lib/transactions/__tests__/invoice-combination.test.ts (20)."""

from collections.abc import Sequence
from decimal import Decimal

from api.transactions.invoice_combination import (
  COMBINATION_MAX_CANDIDATES,
  CombinationInvoice,
  CombinationRow,
  InvoiceCombination,
  find_invoice_combination,
  in_combination_window,
  match_rows_to_invoice_combinations,
)


def inv(
  invoice_id: str,
  counterparty_id: str | None,
  remaining: str | int,
  invoice_date: str | None = "2026-10-01",
  due_date: str | None = "2026-10-31",
  currency: str | None = "SEK",
) -> CombinationInvoice:
  return CombinationInvoice(
    id=invoice_id, counterparty_id=counterparty_id, remaining=Decimal(remaining), invoice_date=invoice_date, due_date=due_date, currency=currency
  )


def bank_row(amount: str | int, date: str = "2026-10-12", *, row_id: str = "tx", currency: str | None = None) -> CombinationRow:
  return CombinationRow(id=row_id, amount=Decimal(amount), date=date, currency=currency)


def ids(match: InvoiceCombination[CombinationInvoice] | None) -> list[str] | None:
  return None if match is None else [invoice.id for invoice in match.invoices]


def found(row: CombinationRow, pool: Sequence[CombinationInvoice]) -> list[str] | None:
  return ids(find_invoice_combination(row, pool))


class TestFindInvoiceCombination:
  def test_finds_the_two_invoices_of_one_supplier_that_one_payment_settles(self) -> None:
    match = find_invoice_combination(
      bank_row(-11028),
      [
        inv("later-due", "sup-1", 9028, "2026-10-10", "2026-10-31"),
        inv("sooner-due", "sup-1", 2000, "2026-10-10", "2026-10-17"),
        inv("other-supplier", "sup-2", 4500, "2026-10-01", "2026-10-31"),
      ],
    )
    assert match is not None
    assert match.counterparty_id == "sup-1"
    # Oldest due date first: the order the batch dialog lists them.
    assert ids(match) == ["sooner-due", "later-due"]
    assert match.total == 11028

  def test_adds_remainders_in_ore(self) -> None:
    match = find_invoice_combination(bank_row("300.3"), [inv("a", "cus-1", "100.1"), inv("b", "cus-1", "200.2")])
    assert match is not None
    assert ids(match) == ["a", "b"]
    assert match.total == Decimal("300.3")

  def test_proposes_nothing_when_one_invoice_alone_has_the_amount(self) -> None:
    assert found(bank_row(-3000), [inv("a", "sup-1", 1000), inv("b", "sup-1", 2000), inv("c", "sup-2", 3000)]) is None

  def test_proposes_nothing_when_two_different_sets_of_one_supplier_fit(self) -> None:
    assert found(bank_row(-1000), [inv("a", "sup-1", 500), inv("b", "sup-1", 500), inv("c", "sup-1", 500)]) is None

  def test_proposes_nothing_when_sets_of_two_different_counterparties_fit(self) -> None:
    pool = [inv("a", "sup-1", 1000), inv("b", "sup-1", 2000), inv("c", "sup-2", 1500), inv("d", "sup-2", 1500)]
    assert found(bank_row(-3000), pool) is None

  def test_proposes_nothing_when_a_larger_second_set_also_fits(self) -> None:
    # {a, b} and {c, d, e} both make 3000.
    pool = [inv("a", "sup-1", 1800), inv("b", "sup-1", 1200), inv("c", "sup-1", 1100), inv("d", "sup-1", 1000), inv("e", "sup-1", 900)]
    assert found(bank_row(-3000), pool) is None

  def test_never_combines_invoices_of_different_counterparties(self) -> None:
    assert found(bank_row(-11028), [inv("a", "sup-1", 9028), inv("b", "sup-2", 2000)]) is None

  def test_leaves_out_invoices_without_a_counterparty(self) -> None:
    assert found(bank_row(-3000), [inv("a", None, 1000), inv("b", None, 2000)]) is None

  def test_leaves_out_invoices_whose_payment_window_the_row_is_outside(self) -> None:
    old = inv("old", "sup-1", 1000, "2026-06-01", "2026-07-01")
    # 2026-10-12 is more than 45 days past the old invoice's due date.
    assert found(bank_row(-3000), [old, inv("new", "sup-1", 2000, "2026-10-01", "2026-10-31")]) is None
    # Within 45 days of it, the pair is the answer.
    assert found(bank_row(-3000, "2026-08-14"), [old, inv("new", "sup-1", 2000, "2026-08-10", "2026-09-10")]) == ["old", "new"]

  def test_leaves_out_an_invoice_dated_more_than_five_days_after_the_payment(self) -> None:
    pool = [inv("a", "sup-1", 1000, "2026-09-20", "2026-10-20"), inv("future", "sup-1", 2000, "2026-10-07", "2026-11-06")]
    assert found(bank_row(-3000, "2026-10-01"), pool) is None

  def test_caps_the_set_size(self) -> None:
    pool = [inv(name, "cus-1", 1000 + i * 100) for i, name in enumerate("abcde")]
    assert found(bank_row(6000), pool) is None
    assert ids(find_invoice_combination(bank_row(6000), pool, max_size=5)) == ["a", "b", "c", "d", "e"]

  def test_proposes_nothing_when_one_counterparty_has_more_eligible_invoices_than_can_be_searched(self) -> None:
    pool = [
      inv("x", "sup-1", "7000.11"),
      inv("y", "sup-1", "3000.22"),
      *(inv(f"filler-{i}", "sup-1", f"1.{i:02d}") for i in range(COMBINATION_MAX_CANDIDATES - 1)),
    ]
    row = bank_row("-10000.33")
    assert found(row, pool) is None
    assert ids(find_invoice_combination(row, pool, max_candidates=COMBINATION_MAX_CANDIDATES + 1)) == ["x", "y"]

  def test_is_not_blocked_by_many_small_invoices_that_together_owe_less_than_the_row(self) -> None:
    pool = [
      inv("x", "sup-1", 9028),
      inv("y", "sup-1", 2000),
      *(inv(f"small-{i}", "sup-2", 50 + i) for i in range(COMBINATION_MAX_CANDIDATES + 2)),
    ]
    assert found(bank_row(-11028), pool) == ["x", "y"]

  def test_proposes_nothing_when_the_search_runs_past_its_budget(self) -> None:
    pool = [inv("a", "sup-1", 1000), inv("b", "sup-1", 2000), inv("c", "sup-1", 400)]
    assert found(bank_row(-3000), pool) == ["a", "b"]
    assert find_invoice_combination(bank_row(-3000), pool, node_budget=1) is None

  def test_works_in_kronor_only(self) -> None:
    a = inv("a", "sup-1", 1000)
    assert found(bank_row(-3000, currency="EUR"), [a, inv("b", "sup-1", 2000)]) is None
    assert found(bank_row(-3000), [a, inv("b", "sup-1", 2000, currency="EUR")]) is None
    # A NULL currency on either side is kronor.
    assert found(bank_row(-3000, currency=None), [inv("a", "sup-1", 1000, currency=None), inv("b", "sup-1", 2000)]) == ["a", "b"]

  def test_proposes_nothing_for_a_zero_row(self) -> None:
    assert found(bank_row(0), [inv("a", "sup-1", 0)]) is None


class TestInCombinationWindow:
  def test_spans_five_days_before_the_invoice_date_to_45_days_after_the_due_date(self) -> None:
    def inside(day: str) -> bool:
      return in_combination_window(day, invoice_date="2026-10-10", due_date="2026-10-31")

    assert inside("2026-10-05") is True
    assert inside("2026-10-04") is False
    assert inside("2026-12-15") is True
    assert inside("2026-12-16") is False

  def test_assumes_30_day_terms_when_one_date_is_missing_and_excludes_an_invoice_with_neither(self) -> None:
    assert in_combination_window("2026-10-01", invoice_date=None, due_date="2026-10-31") is True
    assert in_combination_window("2026-09-25", invoice_date=None, due_date="2026-10-31") is False
    assert in_combination_window("2026-12-15", invoice_date="2026-10-01", due_date=None) is True
    assert in_combination_window("2026-12-16", invoice_date="2026-10-01", due_date=None) is False
    assert in_combination_window("2026-10-01", invoice_date=None, due_date=None) is False


class TestMatchRowsToInvoiceCombinations:
  CUSTOMER = [inv("c1", "cus-1", 400), inv("c2", "cus-1", 600)]
  SUPPLIER = [inv("s1", "sup-1", 9028), inv("s2", "sup-1", 2000)]

  def test_matches_a_payment_against_supplier_invoices_and_a_receipt_against_customer_invoices(self) -> None:
    out = match_rows_to_invoice_combinations(
      # The same amounts with the directions swapped find nothing.
      [bank_row(-11028, row_id="pay"), bank_row(1000, row_id="receipt"), bank_row(-1000, row_id="pay-1000"), bank_row(0, row_id="zero")],
      customer=self.CUSTOMER,
      supplier=self.SUPPLIER,
    )
    assert {row_id: ids(match) for row_id, match in out.items()} == {"pay": ["s1", "s2"], "receipt": ["c1", "c2"]}

  def test_proposes_a_set_for_neither_row_when_two_rows_claim_the_same_invoices(self) -> None:
    out = match_rows_to_invoice_combinations(
      [bank_row(-11028, row_id="pay"), bank_row(-11028, row_id="pay-duplicate"), bank_row(1000, row_id="receipt")],
      customer=self.CUSTOMER,
      supplier=self.SUPPLIER,
    )
    assert list(out) == ["receipt"]
