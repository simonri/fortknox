"""Resolve a settlement account to its cash_accounts row and the scope arguments the reconciliation functions take
(port of src/lib/reconciliation/cash-account-scope.ts).

Calling get_reconciliation_status / run_reconciliation without a cash_account_id makes scope_transactions_to_account
fall back to a currency-only filter: the bank side then sums EVERY same-currency cash account while the GL side stays on
one account (#1290). This helper resolves the row first so callers pass the scope through.

Two resolution modes, deliberately different:

- `account_number` given (a caller naming an account, e.g. the MCP tool's account_number): exactly that account, no
  fallback, so an unknown account stays unknown and the caller can reject it.
- `account_number` omitted (the checks that want "the company's bank"): '1930', and when the company has no 1930 row,
  its PRIMARY cash account.

Lookup failures raise (fail closed); they never degrade into the unscoped path.
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.reconciliation import db

DEFAULT_SETTLEMENT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "bank")
"""The settlement account the reconciliation defaults to when a caller does not name one: the bank account role (BAS 1930
in the SE pack). Always a string."""


@dataclass(frozen=True, slots=True)
class CashAccountScope:
  """The trailing arguments get_reconciliation_status / run_reconciliation need to reconcile ONE cash account."""

  account_number: str
  """The BAS account the GL side is filtered on: the requested account when found, the primary cash account's
  ledger_account when the default '1930' had no row, and '1930' when nothing resolved."""
  currency: str
  cash_account_id: str | None
  include_unassigned: bool
  found: bool
  """False only when the company genuinely has no such row (a failed lookup raises)."""


_COLUMNS = "id, currency, is_primary, ledger_account"


def to_scope(row: dict[str, Any] | None, account_number: str) -> CashAccountScope:
  """toScope. A row with a null is_primary does NOT claim the unassigned rows (Boolean(row.is_primary)); without a row
  the flag is True and moot (the unscoped path ignores it). Known residual (#1299): a primary row still pulls in every
  booked NULL-cash_account_id transaction, including own-account transfers the backfill skipped."""
  ledger = row.get("ledger_account") if row else None
  currency = row.get("currency") if row else None
  return CashAccountScope(
    account_number=account_number if ledger is None else ledger,
    currency="SEK" if currency is None else currency,
    cash_account_id=row.get("id") if row else None,
    include_unassigned=bool(row.get("is_primary")) if row else True,
    found=bool(row),
  )


async def _lookup(session: AsyncSession, company_id: Any, where: str, params: dict[str, Any], message: str) -> dict[str, Any] | None:
  """`.maybeSingle()` on cash_accounts; a failed read raises with `message`."""
  found, error = await db.attempt(
    session,
    lambda: db.one(session, f"SELECT {_COLUMNS} FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND {where}", {"c": str(company_id), **params}),
  )
  if error is not None:
    raise RuntimeError(message) from error
  return found


async def resolve_cash_account_scope(session: AsyncSession, company_id: Any, account_number: str | None = None) -> CashAccountScope:
  """resolveCashAccountScope. (company_id, ledger_account) is UNIQUE and a company has at most one primary row, so each
  lookup is exact."""
  requested = DEFAULT_SETTLEMENT_ACCOUNT if account_number is None else account_number

  row = await _lookup(session, company_id, "ledger_account = :acct", {"acct": requested}, f"Kunde inte hämta kassakonto {requested}")
  if row:
    return to_scope(row, requested)

  if account_number is None:
    primary = await _lookup(session, company_id, "is_primary = true", {}, "Kunde inte hämta företagets primära kassakonto")
    if primary:
      return to_scope(primary, requested)

  return to_scope(None, requested)
