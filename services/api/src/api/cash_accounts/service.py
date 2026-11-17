"""Canonical read/write surface for cash_accounts (port of src/lib/cash-accounts/service.ts, in part, and
resolve-account.ts). The functions banking.api.01's routes and the other modules' callers need are ported (early, by
banking.api.01); the rest are still stubs until banking.api.06 (PLAN 4.10).

Accounted's methods took an RLS-scoped Supabase client and filtered by company_id as defense in depth; here the
company_id predicate is the tenancy.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts import invoice_payee
from api.cash_accounts import primary as primary_rules
from api.cash_accounts.ledger_slots import default_ledger_for_currency, holder_adoptable_by, normalize_iban, overflow_ledger_slots
from api.common.port_stub import PortStub

__all__ = [
  "find_free_ledger_account",
  "get_primary",
  "get_revoked_connection_ids",
  "has_open_transactions",
  "list_for_company",
  "normalize_iban",
  "primary_ineligible_reason",
  "propagate_legacy_payee_write",
  "reenable_if_unused",
  "resolve_account",
  "set_enabled",
  "set_voucher_series",
]

log = structlog.get_logger("cash-accounts")

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def _db_message(error: DBAPIError) -> str:
  return str(error.orig)


def resolve_account(cash_accounts: Sequence[Any], cash_account_id: str | None, currency: str) -> dict[str, Any]:
  """src/lib/cash-accounts/resolve-account.ts resolveAccount: the BAS ledger account for a bank transaction,
  `{"account": "<number>", "fallback": bool}`. The bound cash account's ledger when cash_account_id is set (an id
  not in the list answers 1930 with fallback: the missing link is a data integrity signal), else the one enabled
  account in the currency, else 1930 with fallback."""
  if cash_account_id:
    bound = next((a for a in cash_accounts if a["id"] == cash_account_id), None)
    if bound is not None:
      return {"account": bound["ledger_account"], "fallback": False}
    return {"account": "1930", "fallback": True}
  same_currency = [a for a in cash_accounts if a["enabled"] and a["currency"] == currency]
  if len(same_currency) == 1:
    return {"account": same_currency[0]["ledger_account"], "fallback": False}
  return {"account": "1930", "fallback": True}


async def promote_psd2_cash_account(session: AsyncSession, company_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
  """The `promote_psd2_cash_account(p_company_id, p_payload)` RPC (db_objects: banking, python_service; called by
  src/lib/cash-accounts/service.ts): binds a PSD2 provider account (bank_connection_id, external_uid,
  expected_session_id, currency, ledger_account, iban, enabled, reuse_cash_account_id) to a cash account, merging its
  twins."""
  raise PortStub("function:promote_psd2_cash_account")


async def plan_cash_account_twins(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `plan_cash_account_twins(p_company_id)` RPC (db_objects: banking, python_service; called by
  src/lib/cash-accounts/heal-twins.ts): the twin groups a heal would merge, `{groups: [...]}`."""
  raise PortStub("function:plan_cash_account_twins")


async def heal_cash_account_twins(
  session: AsyncSession, company_id: UUID, expected_fingerprint: str, operation_id: UUID, actor: dict[str, Any]
) -> dict[str, Any]:
  """The `heal_cash_account_twins(p_company_id, p_expected_fingerprint, p_operation_id, p_actor)` RPC (db_objects:
  banking, python_service; called by src/lib/cash-accounts/heal-twins.ts) with its helpers capture_cash_twin_expected_state,
  check_cash_twin_expected_state and cash_repair_state_hash (db_objects platform, python_service; helpers move with the
  RPC, PLAN 4.1 step 5): merges the twin groups plan_cash_account_twins reports, refusing when the fingerprint no
  longer matches."""
  raise PortStub("function:heal_cash_account_twins")


async def verify_cash_account_twin_repair(session: AsyncSession, company_id: UUID, operation_id: UUID) -> dict[str, Any]:
  """The `verify_cash_account_twin_repair(p_company_id, p_operation_id)` RPC (db_objects: banking, python_service): checks
  a finished heal against its captured expected state (check_cash_twin_expected_state, cash_repair_state_hash,
  inspect_cash_account_routing)."""
  raise PortStub("function:verify_cash_account_twin_repair")


async def propagate_legacy_payee_write(session: AsyncSession, company_id: UUID, changes: dict[str, Any]) -> list[str]:
  """Write a settings body's legacy payment-instruction fields (bank_name ... bic, invoice_payment_accounts) through
  to the default payee cash account per currency (migration 20260904010000). Raises on failure. Answers the
  currencies written through (api.cash_accounts.invoice_payee.propagate_legacy_payee_write)."""
  return await invoice_payee.propagate_legacy_payee_write(session, company_id, changes)


async def list_for_company(session: AsyncSession, company_id: str | UUID, opts: dict[str, Any] | None = None) -> list[dict[str, Any]]:
  """The company's cash_accounts rows sorted `is_primary DESC, ledger_account ASC`; `{"enabledOnly": True}` keeps the
  enabled ones. A failed read logs and answers []."""
  enabled_only = bool((opts or {}).get("enabledOnly"))
  sql = "SELECT * FROM cash_accounts WHERE company_id = :c" + (" AND enabled = true" if enabled_only else "") + " ORDER BY is_primary DESC, ledger_account ASC"
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), {"c": company_id})).mappings().all()
  except DBAPIError as e:
    log.error("listForCompany failed", companyId=str(company_id), error=_db_message(e))  # noqa: TRY400 - logged as the TS log.error did
    return []
  return [dict(r) for r in rows]


async def find_pairable_cash_account_by_iban(
  session: AsyncSession, company_id: UUID | str, iban: str, opts: dict[str, Any] | None = None
) -> dict[str, Any] | None:
  """src/lib/cash-accounts/service.ts findPairableCashAccountByIban: the one enabled, non-orphaned cash account an
  own-account transfer may pair with by (normalized) IBAN; `{"excludeCashAccountId": id}` names the transaction's own
  account (its same-currency rows on that IBAN never pair). None when nothing, or more than one candidate, survives.
  Stub (PLAN 4.10) for bookkeeping.api.06's own-account detector."""
  raise PortStub("src/lib/cash-accounts/service.ts:findPairableCashAccountByIban")


def primary_ineligible_reason(account: Any) -> str | None:
  """src/lib/cash-accounts/primary.ts primaryIneligibleReason: why `account` ({enabled, currency, ledger_account})
  cannot be the company's primary, in check order: 'disabled', 'not_sek' (currency upper-cased, None read as ''),
  'not_bank_account' (not BAS 19[2-9]x); None when it can."""
  return primary_rules.primary_ineligible_reason(account)


async def get_primary(session: AsyncSession, company_id: str | UUID, currency: str | None = None) -> dict[str, Any] | None:
  """The primary cash account, optionally for one currency, falling back to the global primary (a company without a
  SEK account still resolves the __PRIMARY_SEK__ sentinel). A failed read logs and counts as no match."""
  params: dict[str, Any] = {"c": company_id}
  sql = "SELECT * FROM cash_accounts WHERE company_id = :c AND is_primary = true"
  if currency:
    sql += " AND currency = :cur"
    params["cur"] = currency.upper()
  row: Mapping[str, Any] | None
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql + " LIMIT 1"), params)).mappings().first()
  except DBAPIError as e:
    log.warning("getPrimary failed", companyId=str(company_id), currency=currency, error=_db_message(e))
    row = None
  if row is not None:
    return dict(row)
  if currency:
    try:
      async with session.begin_nested():
        any_primary = (
          (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c AND is_primary = true"), {"c": company_id})).mappings().all()
        )
    except DBAPIError:
      any_primary = []
    # maybeSingle(): more than one row is an error, so no row.
    if len(any_primary) == 1:
      return dict(any_primary[0])
  return None


async def _connection_statuses(session: AsyncSession, company_id: UUID | str, connection_ids: Sequence[str], *, strict_reads: bool = False) -> dict[str, str]:
  if not connection_ids:
    return {}
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT id, status FROM bank_connections WHERE company_id = :c AND id = ANY(:ids)").bindparams(_IDS),
          {"c": company_id, "ids": [str(i) for i in connection_ids]},
        )
      ).all()
  except DBAPIError as e:
    if strict_reads:
      raise
    log.warning("bank_connections status lookup failed", companyId=str(company_id), error=_db_message(e))
    return {}
  return {str(r.id): r.status for r in rows}


async def get_revoked_connection_ids(session: AsyncSession, company_id: UUID | str, connection_ids: Sequence[str], *, strict_reads: bool = False) -> set[str]:
  """Of the given bank_connection ids, the ones whose connection is 'revoked': those rows hold no live claim. On a
  failed lookup a non-strict caller gets an empty set; strict reads raise."""
  statuses = await _connection_statuses(session, company_id, connection_ids, strict_reads=strict_reads)
  return {cid for cid, status in statuses.items() if status == "revoked"}


async def find_free_ledger_account(
  session: AsyncSession,
  company_id: UUID | str,
  currency: str,
  exclude: Iterable[str] = (),
  *,
  strict_reads: bool = False,
  iban: str | None = None,
) -> str | None:
  """A free BAS class-19 slot for a new bank account (UNIQUE (company_id, ledger_account)): the currency default
  when no row holds it or its holder can be promoted in place to the incoming account (holder_adoptable_by), else
  the first overflow slot (1931-1959, never a currency default, never a held slot, chart-free numbers first).
  `exclude` carries slots already handed out by the caller. None when no slot is free or the lookup fails (strict
  reads raise instead)."""
  excluded = set(exclude)
  preferred = default_ledger_for_currency(currency)
  try:
    async with session.begin_nested():
      rows = (
        (await session.execute(text("SELECT ledger_account, bank_connection_id, iban, currency FROM cash_accounts WHERE company_id = :c"), {"c": company_id}))
        .mappings()
        .all()
      )
  except DBAPIError as e:
    if strict_reads:
      raise
    log.error("findFreeLedgerAccount lookup failed", companyId=str(company_id), error=_db_message(e))  # noqa: TRY400 - logged as the TS log.error did
    return None

  # Chart accounts are advisory: a failed lookup only costs the "don't steal a named bank account" guard.
  chart_taken: set[str] = set()
  try:
    async with session.begin_nested():
      chart_rows = (
        await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number LIKE '19%'"), {"c": company_id})
      ).all()
      chart_taken = {r[0] for r in chart_rows}
  except DBAPIError as e:
    if strict_reads:
      raise
    log.warning("findFreeLedgerAccount chart lookup failed", companyId=str(company_id), error=_db_message(e))

  connection_ids = list(dict.fromkeys(str(r["bank_connection_id"]) for r in rows if r["bank_connection_id"] is not None))
  revoked = await get_revoked_connection_ids(session, company_id, connection_ids, strict_reads=strict_reads)

  any_taken = [r["ledger_account"] for r in rows]
  holder = next((r for r in rows if r["ledger_account"] == preferred), None)
  preferred_free = holder is None or holder_adoptable_by(
    {
      "iban": holder["iban"],
      "currency": holder["currency"],
      "live": holder["bank_connection_id"] is not None and str(holder["bank_connection_id"]) not in revoked,
    },
    {"iban": iban, "currency": currency},
  )
  if preferred not in excluded and preferred_free:
    return preferred

  slots = overflow_ledger_slots([*any_taken, *excluded], chart_taken)
  if slots:
    slot = slots[0]
    if slot in chart_taken:
      log.warning("findFreeLedgerAccount fell back to a chart-occupied slot", companyId=str(company_id), currency=currency, ledger=slot)
    return slot
  log.warning("findFreeLedgerAccount exhausted 1931–1959", companyId=str(company_id), currency=currency)
  return None


async def set_enabled(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, enabled: bool) -> dict[str, Any] | None:
  """Flip `enabled` on a row no bank connection holds; never disable the primary. Both rules are in the UPDATE's
  predicate, so a row that changed since the caller read it is not written. None when no row qualified."""
  sql = "UPDATE cash_accounts SET enabled = :e WHERE company_id = :c AND id = :id AND bank_connection_id IS NULL"
  if not enabled:
    sql += " AND is_primary = false"
  row = (await session.execute(text(sql + " RETURNING *"), {"e": enabled, "c": company_id, "id": cash_account_id})).mappings().one_or_none()
  return dict(row) if row else None


async def has_open_transactions(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> bool:
  """Whether a cash account still has an unbooked, non-ignored transaction. A NULL journal_entry_id alone overcounts:
  a row split over several verifikat (transaction_voucher_links, #1553) is not open work, so junction-anchored rows
  are subtracted. invoice_payments / supplier_invoice_payments anchors are deliberately not (counting one as open
  errs toward refusing the disable). No row cap (BFL 5 kap): every candidate is read."""
  candidates = [
    str(r[0])
    for r in (
      await session.execute(
        text("SELECT id FROM transactions WHERE company_id = :c AND cash_account_id = :ca AND journal_entry_id IS NULL AND is_ignored = false ORDER BY id"),
        {"c": company_id, "ca": cash_account_id},
      )
    ).all()
  ]
  if not candidates:
    return False
  linked = {
    str(r[0])
    for r in (
      await session.execute(
        text("SELECT transaction_id FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = ANY(:ids)").bindparams(_IDS),
        {"c": company_id, "ids": candidates},
      )
    ).all()
  }
  return any(c not in linked for c in candidates)


async def set_voucher_series(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, voucher_series: str | None) -> dict[str, Any] | None:
  """Set or clear (None: follow the per-source-type default) the verifikationsserie override of a cash account."""
  row = (
    (
      await session.execute(
        text("UPDATE cash_accounts SET voucher_series = :v WHERE company_id = :c AND id = :id RETURNING *"),
        {"v": voucher_series, "c": company_id, "id": cash_account_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  return dict(row) if row else None


class CashAccountServiceError(Exception):
  """A thrown `Object.assign(new Error(message), { code })`: errorResponse reads the code."""

  def __init__(self, message: str, code: str | None = None) -> None:
    super().__init__(message)
    if code is not None:
      self.code = code


async def reenable_if_unused(session: AsyncSession, company_id: UUID | str, row: Mapping[str, Any]) -> bool:
  """src/lib/cash-accounts/service.ts reenableIfUnused: turn a disabled account no bank connection holds back on
  because rows are being put on it (the disable guard refuses open transactions on a hidden account). False when
  nothing had to change. An invoice-payee account is refused (CASH_ACCOUNT_DISABLED_PAYEE: only an owner or admin
  turns a payee on). The UPDATE re-asserts `bank_connection_id IS NULL`; matching nothing raises, so the caller binds
  no rows after a re-enable that did not happen."""
  if row.get("enabled") is not False or row.get("bank_connection_id") is not None:
    return False
  if row.get("invoice_payee") is True:
    raise CashAccountServiceError(
      "cash_accounts re-enable refused: the account is an invoice payee, an owner or admin must turn it on", "CASH_ACCOUNT_DISABLED_PAYEE"
    )
  try:
    async with session.begin_nested():
      data = (
        await session.execute(
          text("UPDATE cash_accounts SET enabled = true WHERE company_id = :c AND id = :id AND bank_connection_id IS NULL RETURNING id"),
          {"c": company_id, "id": row["id"]},
        )
      ).all()
  except DBAPIError as e:
    raise CashAccountServiceError(f"cash_accounts re-enable failed: {_db_message(e)}") from e
  if not data:
    raise CashAccountServiceError("cash_accounts re-enable failed: the account changed while it was being turned back on, try again")
  log.info("re-enabled a disabled cash account: transactions are being put on it", companyId=str(company_id), cashAccountId=str(row["id"]))
  return True
