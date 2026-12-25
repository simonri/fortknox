"""The company's primary bank account (port of src/lib/cash-accounts/primary.ts with the make_cash_account_primary
RPC, db_objects banking/python_service; ported early by banking.api.01).

The primary is where bookings land when nothing else says which bank account they belong to: the skattekonto
__PRIMARY_SEK__ counter leg and the owner of transactions with no cash_account_id. So it must be an enabled SEK giro
or bank account (BAS 1920-1999).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.invoice_payee import is_bank_cash_account
from api.common.js_error import database_error_fields
from api.companies.permissions import user_is_company_admin
from api.currency.currency_utils import is_ledger_currency

type PrimaryIneligibleReason = Literal["not_found", "forbidden", "disabled", "not_sek", "not_bank_account"]


@dataclass(frozen=True, slots=True)
class MakePrimaryResult:
  ok: bool
  account: dict[str, Any] | None = None
  reason: PrimaryIneligibleReason | None = None


class CashAccountPrimaryError(Exception):
  """One of make_cash_account_primary's `RAISE EXCEPTION ... USING ERRCODE`: the message and its SQLSTATE."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


def primary_ineligible_reason(account: Mapping[str, Any]) -> Literal["disabled", "not_sek", "not_bank_account"] | None:
  """The UI-side mirror of the rule make_cash_account_primary enforces, in check order."""
  if not account.get("enabled"):
    return "disabled"
  if (account.get("currency") or "").upper() != "SEK":
    return "not_sek"
  if not is_bank_cash_account(account):
    return "not_bank_account"
  return None


def payment_bank_row(rows: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
  """paymentBankRow: the UI-side mirror of resolve_primary_bank_account_row (api.bookkeeping.settlement_account) over a list
  of cash accounts: the primary when it could be made primary today, else the only enabled SEK bank account, else None."""
  primary = next((row for row in rows if row.get("is_primary")), None)
  if primary is not None and primary_ineligible_reason(primary) is None:
    return primary
  banks = [row for row in rows if row["enabled"] and (row.get("kind") or "bank") == "bank" and is_ledger_currency(row.get("currency"))]
  return banks[0] if len(banks) == 1 else None


async def _current_user_id(session: AsyncSession) -> Any:
  return (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()


async def make_cash_account_primary(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> dict[str, Any]:
  """The make_cash_account_primary(p_company_id, p_cash_account_id) RPC: lock the company's booking state and the
  row, check the caller (owner/admin when a user acts) and eligibility, then swap the flag (clear first:
  idx_cash_accounts_one_primary_per_company is not deferrable). Answers the row; raises CashAccountPrimaryError
  with the SQL's messages and SQLSTATEs."""
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": company_id})
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR SHARE"), {"c": company_id})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR SHARE"), {"c": company_id})

  row = (
    (await session.execute(text("SELECT * FROM cash_accounts WHERE id = :id AND company_id = :c FOR UPDATE"), {"id": cash_account_id, "c": company_id}))
    .mappings()
    .one_or_none()
  )
  if row is None:
    raise CashAccountPrimaryError("CASH_ACCOUNT_NOT_FOUND", "P0002")

  if await _current_user_id(session) is not None and not await user_is_company_admin(session, company_id):  # type: ignore[arg-type]
    raise CashAccountPrimaryError("CASH_ACCOUNT_PRIMARY_ADMIN_ONLY: only owner or admin may choose the primary bank account", "42501")

  # Order and reason tokens match primary_ineligible_reason().
  if not row["enabled"]:
    raise CashAccountPrimaryError("CASH_ACCOUNT_PRIMARY_INELIGIBLE: disabled", "23514")
  if (row["currency"] or "").upper() != "SEK":
    raise CashAccountPrimaryError("CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_sek", "23514")
  if not is_bank_cash_account(row):
    raise CashAccountPrimaryError("CASH_ACCOUNT_PRIMARY_INELIGIBLE: not_bank_account", "23514")

  if row["is_primary"]:
    return dict(row)

  await session.execute(
    text("UPDATE cash_accounts SET is_primary = false WHERE company_id = :c AND is_primary AND id <> :id"), {"c": company_id, "id": cash_account_id}
  )
  updated = (
    (
      await session.execute(
        text("UPDATE cash_accounts SET is_primary = true WHERE id = :id AND company_id = :c RETURNING *"), {"id": cash_account_id, "c": company_id}
      )
    )
    .mappings()
    .one()
  )
  return dict(updated)


def _refusal_from_error(message: str) -> PrimaryIneligibleReason | None:
  if "CASH_ACCOUNT_NOT_FOUND" in message:
    return "not_found"
  if "CASH_ACCOUNT_PRIMARY_ADMIN_ONLY" in message:
    return "forbidden"
  for reason in ("disabled", "not_sek", "not_bank_account"):
    if f"CASH_ACCOUNT_PRIMARY_INELIGIBLE: {reason}" in message:
      return reason  # type: ignore[return-value]
  return None


async def make_primary(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> MakePrimaryResult:
  """Make one of the company's cash accounts its primary through make_cash_account_primary, in a savepoint so a
  refusal leaves the request's transaction usable. Not set_cash_account_primary: that one carries the flag for
  system merges and deliberately has no eligibility rule. Writes cash_accounts.is_primary on two rows and nothing
  else; the change is logged to audit_log by the audit_cash_accounts_routing trigger."""
  try:
    async with session.begin_nested():
      account = await make_cash_account_primary(session, company_id, cash_account_id)
  except (CashAccountPrimaryError, DBAPIError) as e:
    fields = database_error_fields(e) if isinstance(e, DBAPIError) else None
    message = str(fields.get("message") or "") if fields else str(e)
    reason = _refusal_from_error(message)
    if reason:
      return MakePrimaryResult(ok=False, reason=reason)
    # A plain Error, as the TS threw: the RPC's code is not carried.
    raise RuntimeError(f"cash_accounts makePrimary failed: {message}") from e
  if not account:
    return MakePrimaryResult(ok=False, reason="not_found")
  return MakePrimaryResult(ok=True, account=account)
