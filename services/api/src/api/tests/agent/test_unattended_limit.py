"""The amount a staged operation would post, and the ceiling of a key that may commit unattended. Port of
src/lib/pending-operations/__tests__/unattended-limit.test.ts (28 cases)."""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.agent.pending.unattended_limit import UnattendedVerdict, exceeds_unattended_limit, price_operation
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines
from api.invoices.batch_allocation_preview import build_batch_allocation_preview

# A EUR invoice the ledger carries at 110 000 kr (10 000 EUR at 11).
EUR_INVOICE = {"currency": "EUR", "exchange_rate": 11, "remaining_amount": 10000, "total": 10000}


def staged_batch(amount: int, allocation: dict[str, Any], invoice: dict[str, Any]) -> tuple[dict[str, Any], Decimal]:
  """A staged match_batch_allocate preview with the lines the real preview builder computes, and the debit side they post."""
  invoice_id = allocation.get("supplier_invoice_id") or allocation["invoice_id"]
  lines = build_batch_allocation_preview(
    {"transaction": {"amount": amount, "date": "2026-11-02"}, "bankAccount": "1930", "allocations": [allocation], "invoices": {invoice_id: invoice}}
  )["lines"]
  posted = line_balance([{"debit_amount": line["debit"], "credit_amount": line["credit"]} for line in lines])
  return {"total_allocated": allocation["amount"], "transaction_amount": amount, "expected_lines": lines}, posted.total_debit


SUPPLIER_GAIN = (-100000, {"kind": "supplier_invoice", "supplier_invoice_id": "si-1", "amount": 100000}, EUR_INVOICE)
CUSTOMER_LOSS = (100000, {"kind": "customer_invoice", "invoice_id": "inv-1", "amount": 100000}, EUR_INVOICE)
ORE_ROUNDING = (
  -1000,
  {"kind": "supplier_invoice", "supplier_invoice_id": "si-2", "amount": 1000},
  {"currency": "SEK", "remaining_amount": 1000.4, "total": 1000.4},
)


class TestPriceOperation:
  @pytest.mark.parametrize(
    ("operation_type", "preview", "price"),
    [
      ("create_voucher", {"total_debit": 1250.5}, "1250.5"),
      ("categorize_transaction", {"amount": 800}, "800"),
      ("create_supplier_invoice_from_inbox", {"total": 4000}, "4000"),
      # jsonb numerics arrive as strings.
      ("create_voucher", {"total_debit": "99999.99"}, "99999.99"),
      # The magnitude: a credit-side negative cannot slip under the ceiling.
      ("categorize_transaction", {"amount": -25000}, "25000"),
      ("link_transaction_journal_entry", {"transaction_amount": 12500}, "12500"),
      ("bulk_book_transactions", {"tx_sum": 88000}, "88000"),
      ("link_supplier_invoice_voucher", {"payment_amount": 4300}, "4300"),
      ("mark_invoice_paid", {"total": 6250}, "6250"),
      # A booking verifikat, by its nested total.
      ("book_invoice", {"journal_entry": {"total_debit": 12500}}, "12500"),
      ("book_supplier_invoice", {"journal_entry": {"total_debit": 800}}, "800"),
      ("create_supplier_payment_batch", {"total_amount": 45000}, "45000"),
      ("bulk_book_invoices", {"total_debit": 90000}, "90000"),
      ("create_expense_claim", {"amount_sek": 350}, "350"),
      ("record_expense_payout", {"total_sek": 1200}, "1200"),
      ("match_expense_payout", {"total_sek": 1200}, "1200"),
      # The IB split per project is priced like the inline rättelse it is.
      ("split_opening_balances_per_project", {"changed_amount_sek": 182500}, "182500"),
      ("correct_entry_lines_inline", {"changed_amount_sek": 182500}, "182500"),
      # Attest releases the invoice for payment: its total in SEK, or the total of a row without one.
      ("approve_supplier_invoice", {"total": 1000, "currency": "EUR", "total_sek": 11250}, "11250"),
      ("approve_supplier_invoice", {"total": 25000, "currency": "SEK"}, "25000"),
      ("approve_supplier_invoice", {"total": 25000, "currency": "USD", "total_sek": None}, "25000"),
    ],
  )
  def test_prices_every_type_that_moves_money(self, operation_type: str, preview: dict[str, Any], price: str) -> None:
    assert price_operation(operation_type, preview) == Decimal(price)

  @pytest.mark.parametrize(
    ("operation_type", "preview"),
    [
      # A count of pairs, not kronor.
      ("reconciliation_match", {"pair_count": 7}),
      # These attach a document to something already booked.
      ("link_document_to_voucher", {}),
      ("attach_document_to_transaction", {"transaction_amount": 999999}),
      ("book_invoice", {"journal_entry": None}),
      ("create_voucher", None),
      ("create_voucher", "not an object"),
      ("create_voucher", {}),
      ("create_voucher", {"total_debit": "kr 1 000"}),
      ("create_voucher", {"total_debit": None}),
      ("create_voucher", {"total_debit": math.inf}),
    ],
  )
  def test_leaves_the_rest_unpriced(self, operation_type: str, preview: Any) -> None:
    assert price_operation(operation_type, preview) is None


class TestBatchAllocation:
  @pytest.mark.parametrize(
    ("preview", "price"),
    [
      # The supplier debt row (244x, no invoice) is far larger than the invoice.
      ({"total_allocated": 1000, "total_fees": 25, "total_debts": 50000, "transaction_amount": -51025}, 51025),
      # A customer payment net of a fee: the invoices' total is the larger side.
      ({"total_allocated": 1250, "total_fees": 50, "transaction_amount": 1200}, 1250),
      ({"total_allocated": 99000}, 99000),
      ({"transaction_amount": "-4300"}, 4300),
      ({"total_allocated": None}, None),
    ],
  )
  def test_without_lines_is_the_larger_of_its_sums(self, preview: dict[str, Any], price: int | None) -> None:
    assert price_operation("match_batch_allocate", preview) == price

  @pytest.mark.parametrize(
    ("batch", "price"),
    [
      # Kursvinst: D 2440 110 000, C 3960 10 000, C 1930 100 000.
      (SUPPLIER_GAIN, "110000"),
      # Kursförlust: D 1930 100 000, D 7960 10 000, C 1510 110 000.
      (CUSTOMER_LOSS, "110000"),
      # Öresavrundning: D 2440 1 000,40, C 3740 0,40, C 1930 1 000.
      (ORE_ROUNDING, "1000.4"),
    ],
  )
  def test_is_the_debit_side_of_its_lines(self, batch: tuple[int, dict[str, Any], dict[str, Any]], price: str) -> None:
    preview, posted = staged_batch(*batch)
    assert (posted, price_operation("match_batch_allocate", preview)) == (Decimal(price), Decimal(price))

  def test_counts_the_moms_rows_of_a_kontantmetoden_invoice_with_reverse_charge(self) -> None:
    lines = [
      {"account_number": "4010", "debit_amount": 80000, "credit_amount": 0},
      *generate_reverse_charge_purchase_lines(base=80000, kind="domestic_services", basis_base=0),
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 80000},
    ]
    balance = line_balance(lines)
    assert (balance.total_debit, balance.balanced) == (100000, True)
    expected = [{"account_number": x["account_number"], "debit": x["debit_amount"], "credit": x["credit_amount"]} for x in lines]
    assert price_operation("match_batch_allocate", {"total_allocated": 80000, "transaction_amount": -80000, "expected_lines": expected}) == 100000

  @pytest.mark.parametrize("expected_lines", [None, "D 2440 1500", [], [None, 7, {"debit": "n/a"}], [{"debit": 0, "credit": 1500}], [{"credit": 1500}]])
  def test_falls_back_on_its_sums_when_the_lines_cannot_be_read(self, expected_lines: Any) -> None:
    # The sums sit below every figure in the lines, so a figure read from them would show in the price.
    sums = {"total_allocated": 4, "total_debts": 1, "transaction_amount": -5}
    assert price_operation("match_batch_allocate", {**sums, "expected_lines": expected_lines}) == 5
    assert price_operation("match_batch_allocate", {"expected_lines": expected_lines}) is None

  def test_reads_lines_stored_as_texts(self) -> None:
    preview = {"total_allocated": 4, "transaction_amount": -5, "expected_lines": [{"debit": "1500.25"}, {"debit": "0"}]}
    assert price_operation("match_batch_allocate", preview) == Decimal("1500.25")


def verdict(
  preview: Any, *, actor_type: str | None = "api_key", limit: Any = 1000, operation_type: str = "create_voucher"
) -> tuple[bool, Decimal | None, Decimal | None]:
  found: UnattendedVerdict = exceeds_unattended_limit(actor_type=actor_type, limit=limit, operation_type=operation_type, preview_data=preview)
  return found.exceeded, found.attempted, found.limit


class TestExceedsUnattendedLimit:
  OVER = {"total_debit": 1000.01}

  @pytest.mark.parametrize("actor_type", ["api_key", "mcp_oauth", "service_account"])
  def test_blocks_a_key_above_its_ceiling_whatever_it_is_called(self, actor_type: str) -> None:
    assert verdict(self.OVER, actor_type=actor_type) == (True, Decimal("1000.01"), 1000)

  def test_the_ceiling_is_inclusive(self) -> None:
    assert verdict({"total_debit": 1000}) == (False, 1000, 1000)

  @pytest.mark.parametrize("actor_type", ["user", "cron", "agent_chat", "system", None])
  def test_never_stops_anyone_but_a_key(self, actor_type: str | None) -> None:
    assert not verdict(self.OVER, actor_type=actor_type)[0]
    # A person approves an attest of any size in the app.
    assert not verdict({"total": 25000, "total_sek": 25000}, actor_type=actor_type, operation_type="approve_supplier_invoice")[0]

  @pytest.mark.parametrize("limit", [None, 0, -5, math.nan])
  def test_no_usable_ceiling_is_unlimited(self, limit: Any) -> None:
    assert not verdict(self.OVER, limit=limit)[0]

  def test_lets_through_what_cannot_be_priced(self) -> None:
    assert verdict({"pair_count": 7}, operation_type="reconciliation_match") == (False, None, 1000)

  @pytest.mark.parametrize(
    ("operation_type", "limit", "preview", "attempted"),
    [
      ("match_batch_allocate", 1000, {"total_allocated": 10_000_000}, 10_000_000),
      # The supplier debt row takes the verifikat over.
      ("match_batch_allocate", 1000, {"total_allocated": 500, "total_debts": 20000, "transaction_amount": -20500}, 20500),
      # The kursdifferens does, with both sums under the ceiling.
      ("match_batch_allocate", 105000, staged_batch(*SUPPLIER_GAIN)[0], 110000),
      ("split_opening_balances_per_project", 10000, {"changed_amount_sek": 182500}, 182500),
      ("approve_supplier_invoice", 10000, {"total": 1000, "currency": "EUR", "total_sek": 11250}, 11250),
    ],
  )
  def test_blocks_the_other_types_over_the_ceiling(self, operation_type: str, limit: int, preview: dict[str, Any], attempted: int) -> None:
    assert verdict(preview, operation_type=operation_type, limit=limit) == (True, attempted, limit)
