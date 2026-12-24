"""src/lib/invoices/supplier-settlement-side.ts (invoicing.api.12, ported early by invoicing.api.04): which line of a
posted verifikat settles a supplier invoice.

The rule lives once, in purchasing's `supplier_invoice_settlement_side` function, which the
link_supplier_invoice_to_voucher RPC reads too, so what the matcher offers and what the RPC accepts cannot drift:

  ap_debit     the 244x debit: faktureringsmetoden, and any invoice that carries a registration verifikat.
  bank_credit  the 19xx credit: a kontantmetod company's invoice with no registration verifikat, where Dr cost,
               Dr 2641 / Cr 19xx IS the whole booking. The owner may have paid with private money instead (crm#1817):
               Cr 2018 (enskild firma) or Cr 2893 (aktiebolag). That credit counts only on a verifikat that books a
               purchase, never on an owner's deposit or loan: settles_on_account and voucher_books_purchase, the twins
               of the SQL's supplier_invoice_settlement_line() and supplier_invoice_voucher_books_purchase().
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
from api.companies.forms import SE_AKTIEBOLAG, SE_ENSKILD_FIRMA
from api.money import to_double
from api.supplier_invoices import service as supplier_invoices_service

log = structlog.get_logger("supplier-settlement-side")

type SupplierSettlementSideName = Literal["ap_debit", "bank_credit"]


@dataclass(frozen=True, slots=True)
class SupplierSettlementSide:
  side: SupplierSettlementSideName
  account_prefix: str
  """BAS account prefix of the settlement line: '244' or '19'."""
  entry_side: Literal["debit", "credit"]
  """Which ledger column carries the settlement amount."""


# The side every supplier invoice had before 20260921190300, and the answer when the function cannot be read.
AP_DEBIT_SIDE = SupplierSettlementSide(side="ap_debit", account_prefix="244", entry_side="debit")


async def resolve_supplier_settlement_side(session: AsyncSession, company_id: Any, supplier_invoice_id: Any) -> SupplierSettlementSide:
  error: str | None = None
  row: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      row = await supplier_invoices_service.supplier_invoice_settlement_side(session, supplier_invoice_id, company_id)
  except DBAPIError as e:
    error = pg_error_message(e)

  known = (
    row is not None
    and row.get("settlement_side") in ("ap_debit", "bank_credit")
    and isinstance(row.get("account_prefix"), str)
    and len(row["account_prefix"]) > 0
    and row.get("entry_side") in ("debit", "credit")
  )
  if error is not None or row is None or not known:
    # A kontantmetod company would silently get the 244x search and an empty candidate list: make it visible.
    log.warning(
      "settlement side unavailable; falling back to the 244x debit", companyId=str(company_id), supplierInvoiceId=str(supplier_invoice_id), message=error
    )
    return AP_DEBIT_SIDE
  assert row is not None
  return SupplierSettlementSide(side=row["settlement_side"], account_prefix=row["account_prefix"], entry_side=row["entry_side"])


_BANK_CREDIT_PREFIX: Final = "19"

# The owner's private funds on the bank_credit side: the account an owner's utlägg is credited to. An employee's utlägg
# (2820) and a förening's 2890 are deliberately not read.
OWNER_PRIVATE_FUNDS_ACCOUNTS: Final[tuple[str, ...]] = (
  SE_ENSKILD_FIRMA.equity.settlement.contribution,
  SE_AKTIEBOLAG.equity.settlement.contribution,
)

# Accounts that can settle on a side besides its account_prefix.
SUPPLIER_SETTLEMENT_ACCOUNTS_BEYOND_PREFIX: Final[Mapping[SupplierSettlementSideName, tuple[str, ...]]] = {
  "bank_credit": OWNER_PRIVATE_FUNDS_ACCOUNTS,
  "ap_debit": (),
}


def settles_on_account(side: SupplierSettlementSide, account_number: str | None, books_purchase: bool) -> bool:
  """Whether a verifikat line on `account_number` is on the settlement side: 244x on ap_debit; on bank_credit 19xx, or the
  owner's private funds when the verifikat books a purchase (`books_purchase`: voucher_books_purchase)."""
  if not account_number:
    return False
  return account_number.startswith(side.account_prefix) or (books_purchase and account_number in SUPPLIER_SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[side.side])


# BAS classes 4 to 7, rörelsens kostnader: a debit there books a purchase.
_COST_ACCOUNT_PREFIXES: Final = ("4", "5", "6", "7")


def voucher_books_purchase(lines: Sequence[Mapping[str, Any]], invoice_line_accounts: Sequence[str]) -> bool:
  """Whether a verifikat books a purchase (crm#1817): a debit on a cost account (class 4 to 7), or on an account the
  invoice's own lines post to (`invoice_line_accounts`: an inventarie on 12xx, a prepaid cost on 17xx), never a 19xx one.
  An owner's deposit or loan (Dr 19xx / Cr 2018 or 2893) and a skuld the owner cleared (Dr 2440 / Cr 2893) do not.

  Adding line accounts can only turn a refusal into an acceptance, so a caller may ask with none first and read the
  invoice's lines only when that answer is False."""

  def books(line: Mapping[str, Any]) -> bool:
    account = line["account_number"]
    if not account or line["debit_amount"] is None or not to_double(line["debit_amount"]) > 0:
      return False
    return account.startswith(_COST_ACCOUNT_PREFIXES) or (not account.startswith(_BANK_CREDIT_PREFIX) and account in invoice_line_accounts)

  return any(books(line) for line in lines)


async def supplier_invoice_line_posting_accounts(session: AsyncSession, supplier_invoice_id: Any) -> list[str]:
  """The accounts the supplier invoice's own lines post to, each once, in the lines' id order. Raises on a failed read."""
  accounts = await session.execute(
    text("SELECT account_number FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:id AS uuid) ORDER BY id"), {"id": str(supplier_invoice_id)}
  )
  return list(dict.fromkeys(account for account in accounts.scalars() if account))


async def vouchers_booking_purchase(session: AsyncSession, supplier_invoice_id: Any, entry_ids: Sequence[str]) -> set[str]:
  """The vouchers among `entry_ids` that book a purchase for the invoice, for the bank_credit candidate search. The
  invoice's line accounts are read only when some voucher needs them. Raises on a failed read."""
  if not entry_ids:
    return set()
  lines_by_entry: dict[str, list[dict[str, Any]]] = {}
  for line in await fetch_lines_by_entry_ids(session, list(entry_ids), "id, journal_entry_id, account_number, debit_amount, credit_amount"):
    lines_by_entry.setdefault(str(line["journal_entry_id"]), []).append(line)
  purchases = {entry_id for entry_id, lines in lines_by_entry.items() if voucher_books_purchase(lines, [])}
  undecided = [entry_id for entry_id in lines_by_entry if entry_id not in purchases]
  if undecided:
    line_accounts = await supplier_invoice_line_posting_accounts(session, supplier_invoice_id)
    purchases |= {entry_id for entry_id in undecided if voucher_books_purchase(lines_by_entry[entry_id], line_accounts)}
  return purchases
