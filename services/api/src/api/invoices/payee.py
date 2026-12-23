# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/invoice-payee.ts (ported early by invoicing.api.01): which bank account an invoice asks to be paid
to. A draft stores the chosen cash account (payment_cash_account_id); the payee details are snapshotted onto the
invoice when it is sent, so a later edit of the account never rewrites an issued invoice."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import settlement_account
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import BookkeepingDatabaseError
from api.cash_accounts.invoice_payee import cash_account_payee, is_bank_cash_account, is_usable_invoice_payee
from api.common.invariants import ACCOUNT_NUMBER_RE
from api.invoices.payment_accounts import invoice_requires_payment_account

log = structlog.get_logger("invoices/payee")


async def _load_payee_account(session: AsyncSession, company_id: Any, cash_account_id: str) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT * FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)"), {"c": str(company_id), "id": cash_account_id}
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    raise RuntimeError(f"cash_accounts lookup failed: {pg_error_message(e)}") from e
  return pg_row(row) if row is not None else None


@dataclass(slots=True)
class PayeeChoice:
  ok: bool
  fields: dict[str, Any] | None = None
  code: str | None = None
  details: dict[str, Any] | None = None


async def resolve_invoice_payee_choice(session: AsyncSession, company_id: Any, currency: str, cash_account_id: str | None) -> PayeeChoice:
  """The draft's chosen payee: null = back to the per-currency default; otherwise an enabled bank account marked as an
  invoice payee that can be paid in the currency."""
  if not cash_account_id:
    return PayeeChoice(ok=True, fields={"payment_cash_account_id": None, "payment_details": None})
  account = await _load_payee_account(session, company_id, cash_account_id)
  if account is None or not is_bank_cash_account(account) or not is_usable_invoice_payee(account, currency):
    if account is None:
      reason = "not_found"
    elif not is_bank_cash_account(account):
      reason = "not_bank_account"
    elif not account.get("enabled"):
      reason = "disabled"
    elif not account.get("invoice_payee"):
      reason = "not_payee"
    else:
      reason = "unusable_for_currency"
    return PayeeChoice(ok=False, code="INVOICE_PAYEE_ACCOUNT_INVALID", details={"cash_account_id": cash_account_id, "currency": currency, "reason": reason})
  return PayeeChoice(ok=True, fields={"payment_cash_account_id": account["id"], "payment_details": cash_account_payee(account)})


@dataclass(slots=True)
class PayeeSnapshot:
  ok: bool
  payee: dict[str, Any] | None = None
  code: str | None = None
  details: dict[str, Any] | None = None


def _js_json(value: Any) -> str:
  return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


async def snapshot_invoice_payee(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], *, persist: bool = True) -> PayeeSnapshot:
  """At send: copy the chosen account's payee details onto the invoice (unless a dry run)."""
  cash_account_id = invoice.get("payment_cash_account_id")
  if not cash_account_id:
    return PayeeSnapshot(ok=True, payee=invoice.get("payment_details"))
  if not invoice_requires_payment_account(
    {
      "credited_invoice_id": invoice.get("credited_invoice_id"),
      "document_type": invoice.get("document_type") or "invoice",
      "total": invoice.get("total"),
    }
  ):
    return PayeeSnapshot(ok=True, payee=invoice.get("payment_details"))
  account = await _load_payee_account(session, company_id, str(cash_account_id))
  if account is None or not is_bank_cash_account(account) or not is_usable_invoice_payee(account, invoice["currency"]):
    return PayeeSnapshot(
      ok=False, code="INVOICE_SEND_PAYMENT_ACCOUNT_INVALID", details={"cash_account_id": str(cash_account_id), "currency": invoice["currency"]}
    )
  payee = cash_account_payee(account)
  current = invoice.get("payment_details")
  if persist and _js_json(current) != _js_json(payee):
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE invoices SET payment_details = CAST(:p AS jsonb) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"p": json.dumps(payee), "id": str(invoice["id"]), "c": str(company_id)},
        )
    except DBAPIError as e:
      log.error("invoice payee snapshot write failed", invoiceId=str(invoice["id"]), error=pg_error_message(e))
      return PayeeSnapshot(
        ok=False,
        code="INVOICE_PAYEE_SNAPSHOT_FAILED",
        details={"cash_account_id": str(cash_account_id), "invoice_id": str(invoice["id"]), "pgMessage": pg_error_message(e)},
      )
  return PayeeSnapshot(ok=True, payee=payee)


async def resolve_invoice_settlement_account(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any]) -> str:
  """The BAS account a manual "mark as paid" debits: the chosen payee account's ledger account (1930, 1931, ...) when the
  invoice chose one and the row still exists, else the company's primary bank account. Bank-transaction matches never
  come here: they debit the account the money landed on. A failed read raises: a retry is cheap, a verifikat on the wrong
  bank account is a storno."""
  cash_account_id = invoice.get("payment_cash_account_id")
  if not cash_account_id:
    return await settlement_account.resolve_primary_bank_account(session, company_id, log)
  rows = await _cash_accounts(session, company_id, " AND id = CAST(:id AS uuid)", {"id": str(cash_account_id)})
  row = rows[0] if rows else None
  ledger = row["ledger_account"] if row else None
  # Only a live bank account (19xx) may take the debit: a PSP clearing account (1686, 1680, 1584) cleared later by a
  # payout must never receive a bank transfer, and a disabled or deleted account is not where money lands any more. Both
  # fall back to the primary, and say so: the printed invoice named another account, so the bookkeeper must know.
  if not row or not ledger or not re.fullmatch(ACCOUNT_NUMBER_RE, ledger) or not is_bank_cash_account({"ledger_account": ledger}) or row["enabled"] is False:
    log.warning(
      "chosen payee account is not a live bank account; debiting the primary instead",
      cashAccountId=str(cash_account_id),
      ledger=ledger,
      enabled=row["enabled"] if row else None,
      found=bool(row),
    )
    return await settlement_account.resolve_primary_bank_account(session, company_id, log)
  return ledger


async def _cash_accounts(session: AsyncSession, company_id: Any, condition: str = "", params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text(f"SELECT ledger_account, enabled FROM cash_accounts WHERE company_id = CAST(:c AS uuid){condition}"), {"c": str(company_id), **(params or {})}
      )
      return [dict(row) for row in rows.mappings()]
  except DBAPIError as e:
    raise BookkeepingDatabaseError("resolve_settlement_account", pg_error_message(e)) from e


@dataclass(frozen=True, slots=True)
class PaymentAccountResult:
  """InvoicePaymentAccountResult: the account, or INVOICE_PAID_PAYMENT_ACCOUNT_INVALID with its details."""

  account: str = ""
  code: str | None = None
  details: dict[str, Any] | None = None

  @property
  def ok(self) -> bool:
    return self.code is None


async def resolve_invoice_payment_account(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], payment_account: str | None
) -> PaymentAccountResult:
  """The BAS account a manual "mark as paid" debits when the caller may name it (payment_account on the dashboard, v1 and
  agent doors; crm#1823): a company with one account for customer receipts and another for expenses says where the money
  landed instead of taking the invoice's payee or the primary.

  A named account must be one of the company's own enabled cash accounts on a 19xx ledger (kassa, giro, bank): never a PSP
  clearing account, a disabled account, or a ledger the company holds no cash account for. A refusal lists the accounts
  that can be named. No name is resolve_invoice_settlement_account. A failed read raises, as there."""
  if not payment_account:
    return PaymentAccountResult(account=await resolve_invoice_settlement_account(session, company_id, invoice))
  rows = [row for row in await _cash_accounts(session, company_id) if is_cash_ledger(row["ledger_account"])]
  named = next((row for row in rows if row["ledger_account"] == payment_account), None)
  if named and named["enabled"] is not False:
    return PaymentAccountResult(account=named["ledger_account"])
  return PaymentAccountResult(
    code="INVOICE_PAID_PAYMENT_ACCOUNT_INVALID",
    details={
      "payment_account": payment_account,
      "reason": "not_cash_ledger" if not is_cash_ledger(payment_account) else "disabled" if named else "not_found",
      "available_payment_accounts": sorted(row["ledger_account"] for row in rows if row["enabled"] is not False),
    },
  )
