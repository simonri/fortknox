"""The verifikat rows a staged match of one bank row to one customer invoice will post, for the staging preview (port of
src/lib/invoices/customer-match-expected-lines.ts, crm#1813): without them a kursvinst or kursförlust on a foreign invoice
first showed after approval. Batch matches carry theirs in api.invoices.batch_allocation_preview.

Read only. The rows come from the builders book_customer_bank_match books with (api.invoices.book_customer_bank_match), fed
the same arguments in the same order. When that function changes its routing, this one changes with it.

A preview never refuses: anything the booking would refuse (a missing booking rate, an unreadable accounting method)
answers None here and the staging goes on, with the refusal where it always was.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines, invoice_match_clearing_invoice_of
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common.port_stub import PortStub
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.sale_first import SaleFirstPlan


async def customer_match_expected_lines(
  session: AsyncSession,
  company_id: UUID | str,
  log: Any,
  transaction: Mapping[str, Any],
  invoice: Mapping[str, Any],
  match_plan: Mapping[str, Any],
  sale_plan: SaleFirstPlan,
) -> dict[str, Any] | None:
  """customerMatchExpectedLines: {expected_lines: [{account_number, description, debit, credit}], expected_lines_balanced}
  or None. `transaction`: {amount, amount_sek?, currency, exchange_rate?, cash_account_id?}; `invoice` has its items and
  customer joined; `match_plan` is an accepted plan_transaction_invoice_match."""
  # A bank row without a currency cannot be previewed: staging goes on as before.
  if not transaction.get("currency"):
    return None
  try:
    # The savepoint keeps a failed read from ending the staging's transaction.
    async with session.begin_nested():
      return await _expected_lines(session, company_id, log, transaction, invoice, match_plan, sale_plan)
  except PortStub:
    raise
  except Exception as err:
    log.warning("customer match preview: the expected lines could not be built (staging continues without them)", error=str(err))
    return None


async def _expected_lines(
  session: AsyncSession,
  company_id: UUID | str,
  log: Any,
  transaction: Mapping[str, Any],
  invoice: Mapping[str, Any],
  match_plan: Mapping[str, Any],
  sale_plan: SaleFirstPlan,
) -> dict[str, Any] | None:
  settings: Mapping[str, Any] | None = None
  read_error: DBAPIError | None = None
  try:
    async with session.begin_nested():
      settings = (
        (await session.execute(text("SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c"), {"c": company_id}))
        .mappings()
        .one_or_none()
      )
  except DBAPIError as err:
    read_error = err
  method = check_accounting_method(SettingsRead(data=settings, error=read_error))
  if not method.ok:
    return None

  fx, overpayment, fee = match_plan["fx"], match_plan["overpayment"], match_plan["fee"]
  is_fully_paid = match_plan["plan"]["isFullyPaid"]
  overpayment_account = overpayment["account"] if overpayment else None
  fee_account = fee["account"] if fee else None
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  is_cash = method.accounting_method == "cash"
  # The booking refuses this shape; there are no rows to show.
  if cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=str(method.accounting_method),
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=is_fully_paid,
  ):
    return None
  payment_account = await resolve_settlement_account(session, company_id, transaction.get("cash_account_id"), log)

  if not invoice_already_booked and is_cash and is_fully_paid:
    entity_type = await resolve_company_entity_type(session, company_id, settings["entity_type"] if settings else None)
    lines = build_invoice_cash_lines(
      invoice,
      entity_type,
      (invoice.get("customer") or {}).get("name"),
      payment_account,
      invoice_cash_bank_sek(transaction),
      overpayment_account,
      {"deferDeductionShare": True, "feeAccount": fee_account},
    )["lines"]
  else:
    carried_sek = sale_plan.receivable_sek if sale_plan.required else await carried_sek_of(session, company_id, "customer", invoice)
    lines = build_invoice_match_clearing_lines(
      transaction,
      invoice_match_clearing_invoice_of(invoice, carried_sek),
      fx["paidInInvoiceCurrency"] if fx["required"] else None,
      payment_account,
      overpayment_account,
      fee_account,
    )["lines"]

  return {
    "expected_lines": [
      {
        "account_number": line["account_number"],
        "description": line.get("line_description") or "",
        "debit": line["debit_amount"],
        "credit": line["credit_amount"],
      }
      for line in lines
    ],
    "expected_lines_balanced": line_balance(lines).balanced,
  }
