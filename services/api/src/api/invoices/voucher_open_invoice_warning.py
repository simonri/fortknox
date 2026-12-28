"""The invoicing block's booking-time warning for a typed verifikat (src/lib/invoices/voucher-open-invoice-warning.ts;
contract api.bookkeeping.voucher_block_warnings): the verifikat settles kundfordringar or leverantörsskulder by exactly
what an open invoice has left to pay.

A payment is meant to be matched to its invoice: the match books the same lines and marks the invoice paid. A verifikat
typed straight onto the control account books the money but leaves the invoice open, so the reskontra keeps saying "unpaid"
while the account says "settled".

What counts: the verifikat's net credit on the customer receivables account, or its net debit on the supplier payables
account, equal to the remaining amount of an invoice that is still owed. Invoices in kronor only: a foreign invoice's
remaining amount is not the amount the account carries. A rättelse and an ingående balans are left alone: neither is a
payment being typed. The person confirms like every other warning when the posting is meant.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.line_side import js_number_or_zero
from api.bookkeeping.voucher_block_warnings import VoucherBlockWarningInput
from api.common.format import format_currency
from api.currency.currency_utils import is_kronor_currency
from api.invoices.collections_rows import read_rows
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES, OWED_INVOICE_STATUSES
from api.money import from_double, round_ore_double

# At most this many invoices are named; one is the usual case.
_NAMED_INVOICES = 3


def _warning(kind: str, account: str, amount: Decimal, covered: list[tuple[str, str]]) -> dict[str, Any]:
  numbers = ", ".join(number for _, number in covered if number)
  named = f" {numbers}" if numbers else ""
  several = len(covered) > 1
  if kind == "customer":
    owes_sv = f"kundfakturorna{named} var för sig har kvar att betala" if several else f"kundfaktura{named} har kvar att betala"
    owes_en = f"customer invoices{named} each have left to pay" if several else f"customer invoice{named} has left to pay"
  else:
    owes_sv = f"leverantörsfakturorna{named} var för sig har kvar att betala" if several else f"leverantörsfaktura{named} har kvar att betala"
    owes_en = f"supplier invoices{named} each have left to pay" if several else f"supplier invoice{named} has left to pay"
  return {
    "code": "OPEN_INVOICE_COVERS_POSTING",
    "message_sv": f"Verifikationen bokar {format_currency(amount)} mot konto {account}, precis vad {owes_sv}"
    + ". Matcha betalningen mot fakturan i stället: annars står fakturan kvar som obetald i reskontran.",
    "message_en": f"The verifikat posts {format_currency(amount)} to account {account}, exactly what {owes_en}"
    + ". Match the payment to the invoice instead: otherwise the invoice stays open in the ledger of open invoices.",
    "details": {"account_number": account, "amount": amount, "invoices": [{"kind": kind, "id": invoice_id} for invoice_id, _ in covered]},
  }


async def open_invoice_voucher_warning(
  session: AsyncSession,
  company_id: UUID | str,
  input: VoucherBlockWarningInput,  # noqa: A002 (the TS name)
) -> dict[str, Any] | None:
  """openInvoiceVoucherWarning. Raises when a read fails; the guard never lets that stop a booking."""
  if input.get("replaces") or input.get("opening_balance"):
    return None

  receivable_account = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
  payable_account = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
  receivable = payable = 0.0
  for line in input["lines"]:
    debit, credit = js_number_or_zero(line.get("debit_amount")), js_number_or_zero(line.get("credit_amount"))
    if line["account_number"] == receivable_account:
      receivable += credit - debit
    elif line["account_number"] == payable_account:
      payable += debit - credit
  receivable_settled, payable_settled = from_double(round_ore_double(receivable)), from_double(round_ore_double(payable))

  if receivable_settled > 0:
    rows = await read_rows(
      session,
      """SELECT id, invoice_number, currency FROM invoices
         WHERE company_id = CAST(:c AS uuid) AND document_type = 'invoice' AND status = ANY(:statuses) AND remaining_amount = :amount LIMIT :named""",
      c=str(company_id),
      statuses=list(OWED_INVOICE_STATUSES),
      amount=receivable_settled,
      named=_NAMED_INVOICES,
    )
    covered = [(r["id"], r["invoice_number"] or "") for r in rows if is_kronor_currency(r["currency"])]
    if covered:
      return _warning("customer", receivable_account, receivable_settled, covered)

  if payable_settled > 0:
    rows = await read_rows(
      session,
      """SELECT id, supplier_invoice_number, arrival_number, currency FROM supplier_invoices
         WHERE company_id = CAST(:c AS uuid) AND status = ANY(:statuses) AND remaining_amount = :amount AND reversed_at IS NULL LIMIT :named""",
      c=str(company_id),
      statuses=list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
      amount=payable_settled,
      named=_NAMED_INVOICES,
    )
    covered = []
    for r in rows:
      if is_kronor_currency(r["currency"]):
        arrival = "" if r["arrival_number"] is None else str(r["arrival_number"])
        covered.append((r["id"], arrival if r["supplier_invoice_number"] is None else r["supplier_invoice_number"]))
    if covered:
      return _warning("supplier", payable_account, payable_settled, covered)
  return None
