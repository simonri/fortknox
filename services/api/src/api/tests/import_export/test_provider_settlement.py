"""Port of src/lib/providers/__tests__/settlement.test.ts (15 cases)."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers.settlement import NOTHING_SETTLED, InvoiceSettlement, resolve_invoice_settlement


def settle(lifecycle: str, balance: int, total: int = 1000, *, paid: bool = False, last: str | None = None, source: str = "balance") -> InvoiceSettlement:
  stated: dict[str, Any] = {"paid": paid, "balance": {"value": balance, "currencyCode": "SEK"}, "source": source}
  return resolve_invoice_settlement(stated if last is None else {**stated, "lastPaymentDate": last}, lifecycle, Decimal(total))


def test_a_fully_paid_invoice_is_dated_from_the_provider_payment_date() -> None:
  assert settle("booked", 0, last="2026-02-05") == InvoiceSettlement("paid", Decimal(1000), Decimal(0), "2026-02-05")


def test_an_unnamed_payment_date_stays_unknown() -> None:
  assert settle("booked", 0) == InvoiceSettlement("paid", Decimal(1000), Decimal(0), None)


def test_an_empty_payment_date_is_none() -> None:
  assert settle("booked", 0, last="").paid_at is None


def test_a_partial_payment_has_both_amounts_and_no_paid_date() -> None:
  assert settle("sent", 300, last="2026-02-05") == InvoiceSettlement("partially_paid", Decimal(700), Decimal(300), None)


def test_a_still_open_invoice_keeps_its_lifecycle_status() -> None:
  assert settle("overdue", 1000) == InvoiceSettlement(None, Decimal(0), Decimal(1000), None)


def test_a_zero_total_is_never_settled_on_a_balance_alone() -> None:
  assert settle("booked", 0, 0).status is None


def test_a_provider_that_says_a_zero_total_is_paid_is_honoured() -> None:
  assert settle("paid", 0, 0, paid=True).status == "paid"


def test_a_zero_balance_never_overrides_an_explicit_unpaid_enum() -> None:
  assert settle("booked", 0, source="enum") == InvoiceSettlement(None, Decimal(0), Decimal(1000), None)


@pytest.mark.parametrize(
  ("lifecycle", "paid"),
  [
    # A paid flag settles the invoice whatever the balance says.
    ("booked", True),
    # So does a lifecycle saying paid when the money fields are silent.
    ("paid", False),
  ],
)
def test_a_paid_flag_or_lifecycle_settles_whatever_the_balance_says(lifecycle: str, *, paid: bool) -> None:
  assert settle(lifecycle, 1000, paid=paid) == InvoiceSettlement("paid", Decimal(1000), Decimal(0), None)


def test_an_overpaid_or_over_stated_balance_never_gives_a_negative_amount() -> None:
  assert settle("sent", -200) == InvoiceSettlement("paid", Decimal(1000), Decimal(0), None)
  assert settle("sent", 1200) == InvoiceSettlement(None, Decimal(0), Decimal(1200), None)


def test_an_unissued_document_owes_its_total_and_stays_as_it_is() -> None:
  assert settle("draft", 1000) == InvoiceSettlement(None, Decimal(0), Decimal(1000), None)


def test_a_draft_that_is_only_a_mappers_fallback_keeps_the_money_its_fields_state() -> None:
  assert settle("draft", 250, 1250) == InvoiceSettlement("partially_paid", Decimal(1000), Decimal(250), None)
  assert settle("draft", 0, 1250, paid=True) == InvoiceSettlement("paid", Decimal(1250), Decimal(0), None)


def test_a_voided_document_neither_collected_nor_owes_anything() -> None:
  assert settle("cancelled", 0, paid=True, last="2026-02-05") == NOTHING_SETTLED
  assert settle("cancelled", 1000) == NOTHING_SETTLED


def test_an_original_the_source_credited_keeps_its_status_and_the_money_its_fields_state() -> None:
  assert settle("credited", 0, paid=True, last="2026-02-05") == InvoiceSettlement(None, Decimal(1000), Decimal(0), "2026-02-05")
  assert settle("credited", 300) == InvoiceSettlement(None, Decimal(700), Decimal(300), None)
