"""Settling a supplier invoice with a payment, the one path the mark-paid doors take
(src/lib/invoices/settle-supplier-payment.ts).

plan_supplier_settlement and book_supplier_settlement are stubs (PLAN 4.10), needed by purchasing's mark-paid POST and
its preview (purchasing.delta.02, .03); invoicing.api.27 ports them. The shapes below are what those doors read and the
input mapping is ported (RULINGS 1), so the port fills in the two functions.
"""

from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


class SupplierSettlementInput(TypedDict):
  amount: NotRequired[Any]
  """In the invoice's currency. Omitted: all that is still owed."""
  payment_date: NotRequired[str | None]
  """Omitted: today in Sweden."""
  amount_sek: NotRequired[Any]
  """The SEK that left the payment account, for a foreign invoice."""
  exchange_rate_difference: NotRequired[Any]
  """Cleared SEK minus paid SEK, the alternative to amount_sek."""
  payment_account: NotRequired[str | None]
  """The BAS account credited. Omitted: the company's primary bank account."""
  lines: NotRequired[list[dict[str, Any]] | None]
  """The person's own rows instead of the generated verifikat."""
  notes: NotRequired[str | None]
  force: NotRequired[bool | None]
  """Book past the duplicate warning. Never past any other refusal."""


class SupplierSettlementPlan(TypedDict):
  invoice: Mapping[str, Any]
  input: SupplierSettlementInput
  payment_date: str
  payment_amount: Any
  """The debt this payment settles, in the invoice's currency."""
  payment_account: str
  """The account a generated verifikat credits: the named one, else the primary bank account."""
  new_paid_amount: Any
  new_remaining: Any
  new_status: str
  paid_at: str | None
  accounting_method: str
  invoice_already_booked: bool
  use_cash_entry: bool
  """Kontantmetoden on a never-booked invoice: the payment books the cost and the moms."""
  clearing_sek: Any
  """SEK off 2440 on the clearing path; the payment amount otherwise."""
  exchange_rate_difference: Any
  registration: Mapping[str, Any]
  """planRegistrationBeforeSettlement's ok result, with the TS's keys: {ok, required, entry?, payableSek?, ...}."""
  lines_period_id: str | None
  overrides_duplicate_guard: bool
  last_payment_account: str | None


class SupplierSettlementResult(TypedDict):
  new_status: str
  new_paid_amount: Any
  new_remaining: Any
  paid_at: str | None
  journal_entry_id: str
  registration_journal_entry_id: str | None
  """The registration verifikat this payment booked first, else None."""


def supplier_settlement_input(body: Mapping[str, Any]) -> SupplierSettlementInput:
  """supplierSettlementInput: a mark-paid request body (MarkSupplierInvoicePaidSchema) as settlement input."""
  return {
    "amount": body.get("amount"),
    "payment_date": body.get("payment_date"),
    "amount_sek": body.get("amount_sek"),
    "exchange_rate_difference": body.get("exchange_rate_difference"),
    "payment_account": body.get("payment_account") or None,
    "lines": body.get("lines"),
    "notes": body.get("notes"),
    "force": body.get("force"),
  }


async def plan_supplier_settlement(ctx: OperationContext, invoice: Mapping[str, Any], input_: SupplierSettlementInput) -> OperationOutcome:
  """Every check of a payment of `invoice` (its row with supplier and items), writing nothing: the SupplierSettlementPlan
  in `data`, or the refusal."""
  raise PortStub("src/lib/invoices/settle-supplier-payment.ts:planSupplierSettlement")


async def book_supplier_settlement(ctx: OperationContext, plan: SupplierSettlementPlan, actor: Mapping[str, Any]) -> OperationOutcome:
  """Book a plan: the registration first when it is required, then the payment verifikat, its row and the status. The
  SupplierSettlementResult in `data`, the registration's `warnings` beside it."""
  raise PortStub("src/lib/invoices/settle-supplier-payment.ts:bookSupplierSettlement")
