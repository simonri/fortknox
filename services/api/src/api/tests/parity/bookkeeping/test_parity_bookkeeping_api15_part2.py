"""bookkeeping.api.15 part 2 against Node: skatteverket-share.ts, sql-posting-business-events.ts, supplier-debt-lines.ts,
supplier-invoice-business-events.ts, supplier-invoice-line-totals.ts, supplier-invoice-rest-status.ts, and
supplierInvoiceReverseChargeAccountConflict of supplier-invoice-registration-lines.ts
(docs/port/tools/parity/record_bookkeeping_api15_part2.py)."""

from collections.abc import Callable
from typing import Any

import pytest
from api.bookkeeping import (
  posting_port,
  skatteverket_share,
  sql_posting_business_events,
  supplier_debt_lines,
  supplier_invoice_business_events,
  supplier_invoice_line_totals,
  supplier_invoice_rest_status,
)
from api.bookkeeping.supplier_invoice_registration_lines import supplier_invoice_reverse_charge_account_conflict
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.money import from_double
from api.tests.bookkeeping.booking_template_fakes import fake_vat_treatment_stubs
from api.tests.bookkeeping.vat_box_fakes import fake_vat_boxes

# mappingVersion (a stub of bookkeeping.api.18) as the recording ran it: a build without a commit id.
SOURCES = {
  "bookingTemplate": "se.booking-template@unversioned",
  "customerPayment": "se.customer-payment-lines@unversioned",
  "expenseClaim": "se.expense-claim@unversioned",
  "supplierInvoice": "se.supplier-invoice-lines@unversioned",
  "supplierPayment": "se.supplier-payment-lines@unversioned",
}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_vat_treatment_stubs(monkeypatch)
  fake_vat_boxes(monkeypatch)
  monkeypatch.setattr(posting_port, "mapping_version", lambda source: SOURCES[source])


def _snake(value: dict[str, Any]) -> Any:
  names = {
    "invoiceId": "invoice_id",
    "partyId": "party_id",
    "voucherDate": "voucher_date",
    "linkBasis": "link_basis",
    "inboxItemId": "inbox_item_id",
    "settledAmount": "settled_amount",
  }
  return {names.get(key, key): inner for key, inner in value.items()}


def _bulk(transaction: Any, context: dict[str, Any]) -> Any:
  return sql_posting_business_events.bulk_booked_bank_line_business_event(transaction, link_basis=context["linkBasis"], template_id=context.get("templateId"))


def _allocation(facts: Any, transaction: Any, basis: Any) -> Any:
  return sql_posting_business_events.batch_allocation_business_event(_snake(facts), transaction, basis)


def _payout(claim: Any, payout: dict[str, Any], basis: Any) -> Any:
  return sql_posting_business_events.expense_payout_business_event(claim, payout_date=payout["payoutDate"], bank_line=payout["bankLine"], link_basis=basis)


def _payment(invoice: Any, entry: Any, facts: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
  return supplier_invoice_business_events.supplier_invoice_payment_business_event(
    invoice,
    entry,
    payment_account=facts["paymentAccount"],
    generated=facts["generated"],
    bank_line=facts["bankLine"],
    context=None if context is None else _snake(context),
  )


def _document(build: Callable[..., Any]) -> Callable[..., Any]:
  return lambda invoice, context=None: build(invoice, None if context is None else _snake(context))


def _as_gross(*args: Any) -> Any:
  read = supplier_invoice_line_totals.read_supplier_invoice_lines_as_gross(*args)
  return None if read is None else {"lines": read["lines"], "grossSum": read["gross_sum"], "vatSum": read["vat_sum"]}


def _conflict(accounts: list[str], chart: Any) -> Any:
  return supplier_invoice_reverse_charge_account_conflict([{"account_number": account} for account in accounts], chart_vat_treatments_of(chart))


PORTS: dict[str, Callable[..., Any]] = {
  "skatteverket_settled": skatteverket_share.skatteverket_settled,
  "open_skatteverket_share": skatteverket_share.open_skatteverket_share,
  "live_receivable_outstanding": skatteverket_share.live_receivable_outstanding,
  "settled_by_invoice": skatteverket_share.skatteverket_settled_by_invoice,
  "bulk_booked_bank_line_event": _bulk,
  "batch_allocation_settled_amount": lambda facts, currency: sql_posting_business_events.batch_allocation_settled_amount(_snake(facts), currency),
  "batch_allocation_event": _allocation,
  "voucher_link_event": lambda facts, basis: sql_posting_business_events.voucher_link_kursdifferens_business_event(_snake(facts), basis),
  "expense_payout_event": _payout,
  "supplier_debt_lines": supplier_debt_lines.supplier_debt_lines,
  "supplier_debt_total": supplier_debt_lines.supplier_debt_total,
  "is_supplier_debt_account": supplier_debt_lines.is_supplier_debt_account,
  "supplier_registration_event": _document(supplier_invoice_business_events.supplier_invoice_registration_business_event),
  "supplier_credit_note_event": _document(supplier_invoice_business_events.supplier_credit_note_business_event),
  "supplier_storno_event": supplier_invoice_business_events.supplier_invoice_storno_business_event,
  "supplier_payment_event": _payment,
  "supplier_totals_gap": supplier_invoice_line_totals.supplier_invoice_totals_gap,
  "supplier_totals_tolerance": lambda count: from_double(supplier_invoice_line_totals.supplier_invoice_totals_tolerance(count)),
  "supplier_totals_exceeds": supplier_invoice_line_totals.exceeds_supplier_invoice_totals_tolerance,
  "supplier_lines_as_gross": _as_gross,
  "is_overdue_payable": supplier_invoice_rest_status.is_overdue_payable,
  "resolve_unsettled_status": supplier_invoice_rest_status.resolve_unsettled_status,
  "reverse_charge_account_conflict": _conflict,
}


@pytest.mark.parametrize("name", PORTS)
def test_matches_ts(name: str, parity_fixture, assert_parity) -> None:
  assert_parity(PORTS[name], parity_fixture(f"bookkeeping/api15_{name}.expected.json.gz"))


def test_no_account_a_momsdeklaration_ruta_reads_can_take_a_debt_row_the_row_carries_no_vat(parity_fixture) -> None:
  [case] = parity_fixture("bookkeeping/api15_vat_account_table_keys.expected.json.gz").cases
  assert "2611" in case.result
  assert [account for account in case.result if supplier_debt_lines.is_supplier_debt_account(account)] == []
