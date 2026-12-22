"""The BAS ledger account a transaction settles from or to (port of lib/bookkeeping/settlement-account.ts).

cash_account_id -> cash_accounts.ledger_account is the only source of truth for a real transaction's settlement
account; a company-wide "last used" setting never is. `log` is the caller's logger (the TS's Logger parameter): the
warnings go through its `warning`.

A failed read surfaces as a DBAPIError here where Supabase returned `{error}`; each read runs in a savepoint so a
degraded branch leaves the caller's transaction usable.
"""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import BookkeepingDatabaseError
from api.cash_accounts import service as cash_accounts
from api.common.refusal import coded_refusal

FALLBACK_ACCOUNT = "1930"

_CANDIDATES = text(
  "SELECT id::text AS id, ledger_account FROM cash_accounts "
  + "WHERE company_id = CAST(:company_id AS uuid) AND enabled = true AND kind = 'bank' AND currency = :currency LIMIT 2"
)
_BY_ID = text("SELECT ledger_account, currency FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)")
_PRIMARY = text(
  "SELECT id::text AS id, ledger_account, enabled, currency FROM cash_accounts WHERE company_id = CAST(:company_id AS uuid) AND is_primary = true"
)


class SettlementAccountRow(TypedDict):
  """The cash account a payment settles on: its cash_accounts id and BAS ledger account. id is None when no row answers
  (the historical 1930 fallback)."""

  id: str | None
  ledger_account: str


async def _fetch_all(session: AsyncSession, statement: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    result = await session.execute(statement, params)
    return [dict(row) for row in result.mappings()]


async def _maybe_single(session: AsyncSession, statement: Any, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()`: the row, None for none; more than one row is an error, as PostgREST's PGRST116."""
  rows = await _fetch_all(session, statement, params)
  if len(rows) > 1:
    raise BookkeepingDatabaseError("resolve_settlement_account", "JSON object requested, multiple (or no) rows returned")
  return rows[0] if rows else None


async def _resolve_unbound_settlement_row(session: AsyncSession, company_id: UUID | str, currency: str, log: Any) -> SettlementAccountRow:
  """The unbound-row answer of resolve_settlement_account, with the row's id: the company's only enabled bank account in
  `currency`, else 1930 with no row.

  Banks only: a company card (kind 'card') is never where an unbound row's money moved, and counting one would flip the
  company's only bank account to 1930 for every NULL row. bank_anchor_settlement_account, capture_bank_booking_context
  and guard_bank_booking_context count the same set."""
  fallback: SettlementAccountRow = {"id": None, "ledger_account": FALLBACK_ACCOUNT}
  try:
    candidates = await _fetch_all(session, _CANDIDATES, {"company_id": str(company_id), "currency": currency})
  except DBAPIError as e:
    # This path historically never queried at all and always returned 1930: degrade to it and warn rather than failing
    # every unbound transaction.
    log.warning(
      "settlement-account currency fallback lookup failed; defaulting to 1930",
      companyId=str(company_id),
      currency=currency,
      error=pg_error_message(e),
    )
    return fallback

  if len(candidates) == 1:
    only = candidates[0]
    if only.get("ledger_account"):
      return {"id": only.get("id"), "ledger_account": only["ledger_account"]}
    # ledger_account is NOT NULL in the schema; a hole here is a data-integrity gap.
    log.warning("settlement-account currency fallback row has no ledger_account; defaulting to 1930", companyId=str(company_id), currency=currency)
  return fallback


async def resolve_settlement_account(
  session: AsyncSession,
  company_id: UUID | str,
  cash_account_id: str | None,
  log: Any,
  currency: str | None = None,
) -> str:
  """The ledger account of the transaction's cash account.

  With no cash_account_id (legacy/unresolved rows), the company's only enabled bank account (kind 'bank', never a
  company card) in the transaction's currency, as the client-side resolveAccount picks it (#1722); zero or several candidates keep the 1930 fallback.

  `currency` is the transaction's own currency (omitted reads as SEK). When given, an explicit cash account in another
  currency is refused (BANK_BOOKING_CURRENCY_MISMATCH); a caller that omits it skips that check.
  """
  transaction_currency = currency if currency is not None else "SEK"
  if not cash_account_id:
    return (await _resolve_unbound_settlement_row(session, company_id, transaction_currency, log))["ledger_account"]

  try:
    data = await _maybe_single(session, _BY_ID, {"id": cash_account_id, "company_id": str(company_id)})
  except DBAPIError as e:
    # An explicit cash_account_id almost certainly resolves to a non-1930 account: fail rather than misbook (a wrong
    # verifikat needs a storno, BFL 5 kap).
    raise BookkeepingDatabaseError("resolve_settlement_account", pg_error_message(e)) from e

  if not data or not data.get("ledger_account"):
    log.warning("settlement-account lookup returned no ledger_account; defaulting to 1930", cashAccountId=cash_account_id)
    return FALLBACK_ACCOUNT

  # The bank-booking guards find this account only in the transaction's currency and refuse every booking otherwise:
  # refuse here, so no preview or staged operation promises a verifikat its approval cannot post.
  if currency is not None and data.get("currency") != currency:
    raise coded_refusal(
      "BANK_BOOKING_CURRENCY_MISMATCH",
      f"The transaction is in {currency} but its bank account {data['ledger_account']} is in {data.get('currency')}: "
      + "no booking or link of it can post on that account.",
    )

  return data["ledger_account"]


async def resolve_primary_bank_account_row(session: AsyncSession, company_id: UUID | str, log: Any) -> SettlementAccountRow:
  """The cash account a payment with no bank row of its own settles on, when nothing else names one: a manual "mark as
  paid" on either ledger, a recovered customer loss, a disposal's proceeds, a dividend or a ROT/RUT payout, and the net
  pay of a salary run booked before any bank transaction exists (#3097), with the account a payment file pays it from
  (crm#1483). resolve_primary_bank_account is this row's ledger account, so the verifikat and the file never differ.

  The company's primary cash account when it could be picked today (enabled, SEK, a giro or bank account), else the
  unbound-SEK-row answer above. A failed primary lookup raises instead of degrading to 1930: a verifikat booked on the
  wrong bank account needs a storno (BFL 5 kap), a retry does not. The dialogs' mirror is payment_bank_row
  (api.cash_accounts.primary)."""
  try:
    primary = await _maybe_single(session, _PRIMARY, {"company_id": str(company_id)})
  except DBAPIError as e:
    raise BookkeepingDatabaseError("resolve_settlement_account", pg_error_message(e)) from e

  if primary and primary.get("ledger_account"):
    reason = cash_accounts.primary_ineligible_reason(primary)
    if reason is None:
      return {"id": primary.get("id"), "ledger_account": primary["ledger_account"]}
    log.warning(
      "primary cash account cannot carry a payment; resolving without it",
      companyId=str(company_id),
      ledgerAccount=primary["ledger_account"],
      reason=reason,
    )

  return await _resolve_unbound_settlement_row(session, company_id, "SEK", log)


async def resolve_primary_bank_account(session: AsyncSession, company_id: UUID | str, log: Any) -> str:
  """The ledger account of resolve_primary_bank_account_row: what a salary verifikat credits the net pay on."""
  return (await resolve_primary_bank_account_row(session, company_id, log))["ledger_account"]
