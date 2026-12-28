"""src/lib/invoices/invoice-settlement-side.ts (ported early by invoicing.delta.09 and .13): which line of a posted
verifikat settles a customer invoice, and whether a verifikat books the invoice's sale. link_invoice_to_voucher_rpc reads
the same functions, so what the dialog offers and what the link accepts cannot drift apart.

  bank_debit  the debit where the money landed: a kontantmetod company's invoice with no booking verifikat, where
              Dr 19xx / Cr 30xx + 26xx IS the whole booking. The money may also have reached the owner privately
              (crm#1580): Dr 2013 / Cr 30xx + 26xx (settles_on_account). The verifikat must book the invoice's sale or
              receivable, never a private withdrawal or an owner's deposit (voucher_books_sale, #146).
  ar_credit   the 151x credit. Every other invoice: faktureringsmetoden, an invoice booked at issue before a switch to
              kontantmetoden, and a kontantmetod invoice carried over the year end (årsomföring, #3440), whose
              receivable sits on 1510.

The side is read by invoice id, on purpose: callers hand the matcher narrow invoice projections without journal_entry_id,
and a projection must not be able to flip the side.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.rows import pg_error_message
from api.companies.forms import SE_ENSKILD_FIRMA
from api.money import ORE_ROUNDING_ACCOUNT, to_double
from api.vat.moms_box_mapping import BookingVatRole, booking_vat_role

log = structlog.get_logger("invoice-settlement-side")

type InvoiceSettlementSideName = Literal["bank_debit", "ar_credit"]


@dataclass(frozen=True, slots=True)
class InvoiceSettlementSide:
  side: InvoiceSettlementSideName
  account_prefix: str
  """BAS account prefix of the settlement line: '19' or '151'."""
  entry_side: Literal["debit", "credit"]
  """Which ledger column carries the settlement amount."""


AR_CREDIT_SIDE: Final = InvoiceSettlementSide(side="ar_credit", account_prefix="151", entry_side="credit")
BANK_DEBIT_SIDE: Final = InvoiceSettlementSide(side="bank_debit", account_prefix="19", entry_side="debit")


def invoice_settlement_side_for(accounting_method: str | None, journal_entry_id: Any) -> InvoiceSettlementSide:
  """invoiceSettlementSideFor: the twin of the SQL invoice_settlement_side(). A missing method is faktureringsmetoden, as in
  the SQL COALESCE."""
  return BANK_DEBIT_SIDE if accounting_method == "cash" and not journal_entry_id else AR_CREDIT_SIDE


# The enskild firma's uttag account (2013 Övriga egna uttag): under kontantmetoden a customer who paid the owner privately
# settles the invoice on this debit (crm#1580).
OWNER_PRIVATE_FUNDS_ACCOUNT: Final[str] = SE_ENSKILD_FIRMA.equity.settlement.withdrawal

# Accounts that settle on a side besides its account_prefix.
SETTLEMENT_ACCOUNTS_BEYOND_PREFIX: Final[Mapping[InvoiceSettlementSideName, tuple[str, ...]]] = {
  "bank_debit": (OWNER_PRIVATE_FUNDS_ACCOUNT,),
  "ar_credit": (),
}


def settles_on_account(side: InvoiceSettlementSide, account_number: str | None) -> bool:
  """Whether a verifikat line on `account_number` is on the settlement side (invoice_settlement_line()): 19xx or 2013 on
  bank_debit, 151x on ar_credit."""
  if not account_number:
    return False
  return account_number.startswith(side.account_prefix) or account_number in SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[side.side]


# BAS class 3, rörelsens inkomster: a credit there books a sale.
_SALE_ACCOUNT_PREFIX: Final = "3"

# Utgående moms on the company's own sale.
_OUTPUT_VAT_ROLES: Final[frozenset[BookingVatRole]] = frozenset({"standard_25", "reduced_12", "reduced_6"})


def _positive(value: Any) -> bool:
  return value is not None and to_double(value) > 0


def voucher_books_sale(lines: Sequence[Mapping[str, Any]], invoice_line_accounts: Sequence[str]) -> bool:
  """Whether a verifikat read on the bank_debit side books this invoice's sale or its receivable
  (invoice_voucher_books_sale(), #146): a credit on revenue (3xxx), on kundfordringar (151x, a receivable booked elsewhere)
  or on an account the invoice's own lines post to (`invoice_line_accounts`: an outlay, a deposit on 2420). Refused: a
  verifikat with none of those credits (a private withdrawal, an owner's deposit), and any that debits 2013 while crediting
  19xx: firm money moved to the owner, which the 2013 debit would count as the customer's payment.

  Adding line accounts can only turn a refusal into an acceptance, so a caller may ask with none first and read the
  invoice's lines only when that answer is False."""

  def account(line: Mapping[str, Any]) -> str:
    return line["account_number"] or ""

  if not any(
    _positive(line["credit_amount"])
    and (account(line).startswith((_SALE_ACCOUNT_PREFIX, AR_CREDIT_SIDE.account_prefix)) or (account(line) and account(line) in invoice_line_accounts))
    for line in lines
  ):
    return False
  owner_withdrawal = any(account(line) == OWNER_PRIVATE_FUNDS_ACCOUNT and _positive(line["debit_amount"]) for line in lines)
  paid_from_funds = any(account(line).startswith(BANK_DEBIT_SIDE.account_prefix) and _positive(line["credit_amount"]) for line in lines)
  return not (owner_withdrawal and paid_from_funds)


def voucher_reverses_sale(lines: Sequence[Mapping[str, Any]], invoice_line_accounts: Sequence[str]) -> bool:
  """Whether a verifikat takes back a sale and does nothing else: the mirror of voucher_books_sale for the refund of a
  kreditfaktura under kontantmetoden, where the money going back books the credit too (Dr 30xx + 26xx / Cr 19xx; BFL 5 kap
  2 § third paragraph lets the books wait until payment).

  Besides the liquid-funds lines (19xx, read by the caller), every debit is on revenue (3xxx), on utgående moms, or on an
  account the original's lines post to (`invoice_line_accounts`), and at least one is on revenue other than the
  öresavrundning or on such a line account; the only other credit is the öresavrundning. So a verifikat of another
  affärshändelse that happens to debit 3740 (a supplier payment, an expense) is not taken for a refund, and neither is a
  debit on 151x, which clears a receivable: the refund of a credit booked elsewhere, not the credit itself."""
  takes_back_sale = False
  for line in lines:
    account = line["account_number"]
    if not account:
      return False
    if account.startswith(BANK_DEBIT_SIDE.account_prefix):
      continue
    if _positive(line["debit_amount"]):
      sale_account = account.startswith(_SALE_ACCOUNT_PREFIX) or account in invoice_line_accounts
      if not sale_account and booking_vat_role(account) not in _OUTPUT_VAT_ROLES:
        return False
      if sale_account and account != ORE_ROUNDING_ACCOUNT:
        takes_back_sale = True
    if _positive(line["credit_amount"]) and account != ORE_ROUNDING_ACCOUNT:
      return False
  return takes_back_sale


async def invoice_line_posting_accounts(session: AsyncSession, invoice_id: Any) -> list[str]:
  """The accounts the invoice's own lines post to (invoice_items.revenue_account), each once. A line without one books a
  class 3 account, which voucher_books_sale accepts anyway. Raises on a failed read."""
  accounts = await session.execute(text("SELECT revenue_account FROM invoice_items WHERE invoice_id = CAST(:id AS uuid) ORDER BY id"), {"id": str(invoice_id)})
  return list(dict.fromkeys(account for account in accounts.scalars() if account))


async def vouchers_booking_sale(session: AsyncSession, invoice_id: Any, entry_ids: Sequence[str]) -> set[str]:
  """The vouchers among `entry_ids` that book the sale or the receivable of the invoice, for the bank_debit candidate
  search. The invoice's line accounts are read only when some voucher needs them. Raises on a failed read."""
  if not entry_ids:
    return set()
  lines_by_entry: dict[str, list[dict[str, Any]]] = {}
  for line in await fetch_lines_by_entry_ids(session, list(entry_ids), "id, journal_entry_id, account_number, debit_amount, credit_amount"):
    lines_by_entry.setdefault(str(line["journal_entry_id"]), []).append(line)
  sales = {entry_id for entry_id, lines in lines_by_entry.items() if voucher_books_sale(lines, [])}
  undecided = [entry_id for entry_id in lines_by_entry if entry_id not in sales]
  if undecided:
    line_accounts = await invoice_line_posting_accounts(session, invoice_id)
    sales |= {entry_id for entry_id in undecided if voucher_books_sale(lines_by_entry[entry_id], line_accounts)}
  return sales


async def invoice_settlement_side(session: AsyncSession, invoice_id: Any, company_id: Any) -> InvoiceSettlementSide | None:
  """The `invoice_settlement_side(p_invoice_id, p_company_id)` function: the side by the company's method and the invoice's
  own booking, or None when the company has no such invoice."""
  row = (
    await session.execute(
      text("""
        SELECT cs.accounting_method, i.journal_entry_id
          FROM invoices i LEFT JOIN company_settings cs ON cs.company_id = i.company_id
         WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
      """),
      {"i": str(invoice_id), "c": str(company_id)},
    )
  ).one_or_none()
  return None if row is None else invoice_settlement_side_for(row.accounting_method, row.journal_entry_id)


async def resolve_invoice_settlement_side(session: AsyncSession, company_id: Any, invoice_id: Any) -> InvoiceSettlementSide:
  """Which side settles the invoice, or the 151x credit when that cannot be read: the side the RPC itself defaults to. The
  TS's second read through its twin of the SQL function is gone: here the function and its twin are one."""
  error: str | None = None
  try:
    async with session.begin_nested():
      side = await invoice_settlement_side(session, invoice_id, company_id)
    if side is not None:
      return side
  except DBAPIError as e:
    error = pg_error_message(e)
  log.warning("settlement side read failed; using the 151x credit", companyId=str(company_id), invoiceId=str(invoice_id), message=error)
  return AR_CREDIT_SIDE
