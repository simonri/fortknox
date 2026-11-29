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

from api.bookkeeping.rows import pg_error_message, pg_row
from api.cash_accounts.invoice_payee import cash_account_payee, is_bank_cash_account, is_usable_invoice_payee
from api.common.invariants import ACCOUNT_NUMBER_RE

log = structlog.get_logger("invoices/payee")


def invoice_requires_payment_account(invoice: Mapping[str, Any]) -> bool:
  """payment-accounts.ts invoiceRequiresPaymentAccount: a credit note, delivery note, proforma or quote asks for no
  payment."""
  return not invoice.get("credited_invoice_id") and invoice.get("document_type") not in ("delivery_note", "proforma", "quote")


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
    {"credited_invoice_id": invoice.get("credited_invoice_id"), "document_type": invoice.get("document_type") or "invoice"}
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
  """The ledger account a payment of this invoice debits: the chosen live bank account, else 1930."""
  cash_account_id = invoice.get("payment_cash_account_id")
  if not cash_account_id:
    return "1930"
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT ledger_account, enabled FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)"),
            {"c": str(company_id), "id": str(cash_account_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    log.warning("settlement account lookup failed; defaulting to 1930", cashAccountId=str(cash_account_id), error=pg_error_message(e))
    return "1930"
  ledger = row["ledger_account"] if row else None
  if not row or not ledger or not re.fullmatch(ACCOUNT_NUMBER_RE, ledger) or not is_bank_cash_account({"ledger_account": ledger}) or row["enabled"] is False:
    log.warning(
      "chosen payee account is not a live bank account; debiting 1930 instead",
      cashAccountId=str(cash_account_id),
      ledger=ledger,
      enabled=row["enabled"] if row else None,
      found=bool(row),
    )
    return "1930"
  return ledger
