"""Canonical read/write surface for cash_accounts (port of src/lib/cash-accounts/service.ts and resolve-account.ts).
Most of it was ported early by banking.api.01 and .02 for their routes; banking.api.06 adds upsert_from_psd2,
ensure_manual_cash_account, set_ledger_account and set_primary. The PSD2 half lives in api.cash_accounts.psd2.

Accounted's methods took an RLS-scoped Supabase client and filtered by company_id as defense in depth; here the
company_id predicate is the tenancy.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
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
from api.cash_accounts.ledger_slots import (
  currency_key,
  default_ledger_for_currency,
  holder_adoptable_by,
  normalize_iban,
  overflow_ledger_slots,
  physical_account_key,
  same_cash_account,
  seeded_row_belongs_to_another,
)
from api.common.js_error import database_error_fields
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency

__all__ = [
  "describe_cash_account_siblings",
  "find_free_ledger_account",
  "find_orphaned_counter_ledger",
  "find_pairable_cash_account_by_iban",
  "guard_booked_counter_lines",
  "guard_counter_legs",
  "load_cash_account_topology",
  "physical_account_key",
  "same_cash_account",
  "should_repoint_to_sibling",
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
  "ensure_manual_cash_account",
]

log = structlog.get_logger("cash-accounts")

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def _db_message(error: DBAPIError) -> str:
  """The server's message of a driver error (the TS's `error.message`), without the adapter's class-name prefix."""
  fields = database_error_fields(error)
  return fields["message"] if fields is not None else str(error.orig)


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
  twins. Ported early by banking.api.01 in api.cash_accounts.psd2."""
  from api.cash_accounts import psd2

  return await psd2.promote_psd2_cash_account(session, company_id, payload)


async def resolve_psd2_ledger_account(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any]) -> dict[str, Any] | None:
  """resolvePsd2LedgerAccount (api.cash_accounts.psd2, ported early by banking.api.01)."""
  from api.cash_accounts import psd2

  return await psd2.resolve_psd2_ledger_account(session, company_id, user_id, input_)


async def plan_cash_account_twins(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The `plan_cash_account_twins(p_company_id)` RPC (db_objects: banking, python_service; called by
  src/lib/cash-accounts/heal-twins.ts): the twin groups a heal would merge and the fingerprint of what it read,
  `{companyId, dryRun: True, groups, fingerprint}` (api.cash_accounts.twin_repair, banking.api.05)."""
  from api.cash_accounts import twin_repair

  return await twin_repair.plan_cash_account_twins(session, company_id)


async def heal_cash_account_twins(
  session: AsyncSession, company_id: UUID | str, expected_fingerprint: str, operation_id: UUID | str, actor: Any
) -> dict[str, Any]:
  """The `heal_cash_account_twins(p_company_id, p_expected_fingerprint, p_operation_id, p_actor)` RPC (db_objects:
  banking, python_service; called by src/lib/cash-accounts/heal-twins.ts) with its helpers capture_cash_twin_expected_state,
  check_cash_twin_expected_state and cash_repair_state_hash (moved with the RPC, PLAN 4.1 step 5): merges the twin
  groups plan_cash_account_twins reports through promote_psd2_cash_account, refusing when the fingerprint no longer
  matches, and records the CashAccountTwinsMerged receipt (api.cash_accounts.twin_repair, banking.api.05)."""
  from api.cash_accounts import twin_repair

  return await twin_repair.heal_cash_account_twins(session, company_id, expected_fingerprint, operation_id, actor)


async def verify_cash_account_twin_repair(session: AsyncSession, company_id: UUID | str, operation_id: UUID | str) -> dict[str, Any]:
  """The `verify_cash_account_twin_repair(p_company_id, p_operation_id)` RPC (db_objects: banking, python_service): checks
  a finished heal against its captured expected state (check_cash_twin_expected_state, cash_repair_state_hash,
  inspect_cash_account_routing; api.cash_accounts.twin_repair, banking.api.05)."""
  from api.cash_accounts import twin_repair

  return await twin_repair.verify_cash_account_twin_repair(session, company_id, operation_id)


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
  bban: str | None = None,
  consent: Sequence[Mapping[str, Any]] | None = None,
) -> str | None:
  """A free BAS class-19 slot for a new bank account (UNIQUE (company_id, ledger_account)): the currency default
  when no row holds it or its holder can be promoted in place to the incoming account (holder_adoptable_by), else
  the first overflow slot (1931-1959, never a currency default, never a held slot, chart-free numbers first).
  `consent` is every account the caller is placing from the same consent, the incoming one included: a seeded row whose
  payment details name another of them is left to that account (seeded_row_belongs_to_another). `exclude` carries slots
  already handed out by the caller. None when no slot is free or the lookup fails (strict
  reads raise instead)."""
  excluded = set(exclude)
  preferred = default_ledger_for_currency(currency)
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""SELECT ledger_account, bank_connection_id, iban, currency, clearing_number, account_number, payee_iban
                      FROM cash_accounts WHERE company_id = :c"""),
            {"c": company_id},
          )
        )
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
  # Also when the named account already has a row of its own: the seeded row and the statement rows on it then stay where
  # they are, never moved to an account its details do not name.
  preferred_free = holder is None or (
    holder_adoptable_by(
      {
        "iban": holder["iban"],
        "currency": holder["currency"],
        "live": holder["bank_connection_id"] is not None and str(holder["bank_connection_id"]) not in revoked,
      },
      {"iban": iban, "currency": currency},
    )
    and not (consent and seeded_row_belongs_to_another(holder, {"iban": iban, "bban": bban, "currency": currency}, consent))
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

  def __init__(self, message: str, code: str | None = None, details: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    if code is not None:
      self.code = code
    if details is not None:
      self.details = details


def is_cash_account_disabled_payee(err: object) -> bool:
  """isCashAccountDisabledPayee: reenable_if_unused's refusal of a turned-off invoice payee, so a caller can answer it as
  a refusal instead of a failure."""
  return isinstance(err, Exception) and getattr(err, "code", None) == "CASH_ACCOUNT_DISABLED_PAYEE"


def cash_account_currency_mismatch(ledger_account: str, account_currency: str | None, currency: str) -> CashAccountServiceError | None:
  """cashAccountCurrencyMismatch: a ledger holds one currency ((company_id, ledger_account) is UNIQUE), so a row in
  another currency can never be bound to the kassakonto already on its ledger. The refusal for that
  (CASH_ACCOUNT_CURRENCY_MISMATCH), or None when the account is in the row's currency or has none recorded. The one
  definition: ensure_manual_cash_account refuses with it, and a door asks it before it stages
  (find_cash_account_currency_mismatch)."""
  upper = currency.upper()
  if not account_currency or account_currency.upper() == upper:
    return None
  return CashAccountServiceError(
    f"Cash account {ledger_account} is denominated in {account_currency}, not {upper}",
    "CASH_ACCOUNT_CURRENCY_MISMATCH",
    {"ledger_account": ledger_account, "account_currency": account_currency, "currency": upper},
  )


def is_cash_account_currency_mismatch(err: object) -> bool:
  return isinstance(err, Exception) and getattr(err, "code", None) == "CASH_ACCOUNT_CURRENCY_MISMATCH"


async def find_cash_account_currency_mismatch(
  session: AsyncSession, company_id: UUID | str, ledger_account: str, currency: str
) -> CashAccountServiceError | None:
  """findCashAccountCurrencyMismatch: the refusal ensure_manual_cash_account would give a row in `currency` on
  `ledger_account`, read without writing anything. None when the ledger has no kassakonto yet or has one in that currency.
  A failed read answers None: the approval checks again before it stores anything."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(text("SELECT currency FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"), {"c": company_id, "l": ledger_account})
      ).one_or_none()
  except DBAPIError:
    return None
  return cash_account_currency_mismatch(ledger_account, row.currency, currency) if row is not None else None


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


def _sqlstate(error: BaseException) -> str | None:
  fields = database_error_fields(error)
  return fields["code"] if fields is not None else None


def _error_code(error: BaseException) -> str | None:
  """The TS's `error.code`: a ported RPC's raised ERRCODE, else the driver error's SQLSTATE."""
  if isinstance(error, DBAPIError):
    return _sqlstate(error)
  code = getattr(error, "code", None)
  return code if isinstance(code, str) else None


async def upsert_from_psd2(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> None:
  """src/lib/cash-accounts/service.ts upsertFromPsd2: promote and mirror a PSD2 account through one database
  transaction (the promote_psd2_cash_account port, in a savepoint). Routing, movable transactions, retirement and
  primary handover either all commit or all roll back; never a fallback to independent table writes after an error.

  `input_` is the UpsertFromPsd2Input: bank_connection_id, external_uid, currency, ledger_account, iban?, bban?,
  name?, balance?, available_balance?, balance_updated_at?, enabled?, reuse_cash_account_id? (the row matched by IBAN,
  promoted in place so it keeps its id, ledger and transactions) and expected_session_id? (rejects a callback or
  selection saved for a replaced bank session). A refusal raises CashAccountServiceError('cash_accounts upsert
  failed: <message>') with the RPC's code."""
  from api.cash_accounts import psd2
  from api.cash_accounts.manage import CashAccountRpcError

  try:
    async with session.begin_nested():
      data = await psd2.promote_psd2_cash_account(session, company_id, dict(input_))
  except (CashAccountRpcError, DBAPIError) as e:
    message = _db_message(e) if isinstance(e, DBAPIError) else str(e)
    raise CashAccountServiceError(f"cash_accounts upsert failed: {message}", _error_code(e)) from e
  cash_account_id = data.get("cashAccountId") if isinstance(data, Mapping) else None
  if not isinstance(cash_account_id, str) or len(cash_account_id) == 0:
    raise CashAccountServiceError("cash_accounts upsert failed: missing promotion acknowledgement")


async def _insert_manual_row(session: AsyncSession, company_id: UUID | str, ledger_account: str, currency: str, name: str) -> Any:
  """The manual row's INSERT, in its own savepoint (a 23505 leaves the transaction usable for the re-read)."""
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO cash_accounts (company_id, ledger_account, currency, name, enabled, is_primary, source)
          VALUES (:c, :l, :cur, :n, true, false, 'manual') RETURNING id
        """),
        {"c": company_id, "l": ledger_account, "cur": currency, "n": name},
      )
    ).scalar_one()


async def ensure_manual_cash_account(session: AsyncSession, company_id: UUID | str, ledger_account: str, currency: str, name: str | None = None) -> str:
  """src/lib/cash-accounts/service.ts ensureManualCashAccount: find (or create) a manual cash account for a BAS ledger
  slot, so transactions ingested outside the PSD2 flow (create_transactions / CSV) carry a real cash_account_id
  instead of NULL. Without the link, reconciliation 404s on the account and the match dialog falls back to 1930
  (issue #1016).

  Manual rows (source='manual', bank_connection_id null) are already first-class: every company is seeded a manual
  1930 the same way, and upsert_from_psd2 promotes a manual holder in place if a bank later claims the slot, so
  pre-creating one here does not race the PSD2 sync.

  Keyed on the (company_id, ledger_account) UNIQUE constraint: a concurrent insert surfaces as 23505, read as "someone
  else won the race" and re-read. The row's currency follows the first transaction that created it; a ledger account
  holds one currency by that same constraint. A disabled row no bank connection holds is turned back on
  (reenable_if_unused). Returns the row's id."""
  try:
    async with session.begin_nested():
      existing = (
        (
          await session.execute(
            text("SELECT id, currency, enabled, bank_connection_id, invoice_payee FROM cash_accounts WHERE company_id = :c AND ledger_account = :l LIMIT 2"),
            {"c": company_id, "l": ledger_account},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise CashAccountServiceError(f"ensureManualCashAccount lookup failed: {_db_message(e)}") from e
  upper = currency.upper()

  # (company_id, ledger_account) is UNIQUE, so a ledger holds exactly one currency. A different-currency transaction
  # pointing at the same ledger is a real conflict (a SEK row landing on a ledger already claimed for USD): refuse
  # with CASH_ACCOUNT_CURRENCY_MISMATCH instead of binding it to the wrong-currency account. Applied to the row found up front and to the winner of a 23505
  # race alike.
  def id_if_same_currency(row: Mapping[str, Any]) -> str:
    mismatch = cash_account_currency_mismatch(ledger_account, row["currency"], currency)
    if mismatch:
      raise mismatch
    return str(row["id"])

  if existing:
    row = dict(existing[0])
    id_ = id_if_same_currency(row)
    await reenable_if_unused(session, company_id, {**row, "id": id_})
    return id_

  trimmed = js_trim(name) if isinstance(name, str) else ""
  try:
    inserted = await _insert_manual_row(session, company_id, ledger_account, upper, trimmed or f"Bankkonto {upper}")
  except DBAPIError as e:
    # Lost the (company_id, ledger_account) race: re-read the winner's row.
    if _sqlstate(e) == "23505":
      reread = (
        (
          await session.execute(
            text("SELECT id, currency FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"), {"c": company_id, "l": ledger_account}
          )
        )
        .mappings()
        .one_or_none()
      )
      if reread is not None:
        return id_if_same_currency(reread)
    log.error("ensureManualCashAccount insert failed", companyId=str(company_id), ledgerAccount=ledger_account, error=_db_message(e))  # noqa: TRY400
    raise CashAccountServiceError(f"ensureManualCashAccount insert failed: {_db_message(e)}") from e
  return str(inserted)


async def set_ledger_account(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, ledger_account: str) -> None:
  """src/lib/cash-accounts/service.ts setLedgerAccount: remap a cash account to a different BAS ledger account. The
  (company_id, ledger_account) UNIQUE constraint is surfaced as an error so the UI can prompt the user to resolve."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE cash_accounts SET ledger_account = :l WHERE company_id = :c AND id = :id"), {"l": ledger_account, "c": company_id, "id": cash_account_id}
      )
  except DBAPIError as e:
    raise CashAccountServiceError(f"cash_accounts setLedgerAccount failed: {_db_message(e)}") from e


async def set_primary(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> None:
  """src/lib/cash-accounts/service.ts setPrimary: mark a cash account as the company's primary through the
  set_cash_account_primary port, so the clear-old-primary and set-new-primary updates happen in one transaction (a
  savepoint here). The intermediate "no primary" state is never visible to concurrent readers: skattekonto-booking's
  __PRIMARY_SEK__ resolver runs through get_primary() and would otherwise see None in the gap."""
  from api.cash_accounts import psd2
  from api.cash_accounts.manage import CashAccountRpcError

  try:
    async with session.begin_nested():
      await psd2.set_cash_account_primary(session, company_id, cash_account_id)
  except (CashAccountRpcError, DBAPIError) as e:
    message = _db_message(e) if isinstance(e, DBAPIError) else str(e)
    raise CashAccountServiceError(f"cash_accounts setPrimary failed: {message}") from e


# ---------------------------------------------------------------------------
# Cash-account topology: twins, orphans and siblings (issue #1643). Ported early by banking.api.01 for the book and
# categorize routes' counter-leg guards.
# ---------------------------------------------------------------------------

_CASH_LEDGER = re.compile(r"^19\d{2}$")


def _id(value: Any) -> str | None:
  return None if value is None else str(value)


@dataclass
class CashAccountTopology:
  """Every cash_accounts row of the company with its connection's status. `orphaned`: ledgers of rows that are not
  live while a live row carries the same (IBAN, currency)."""

  rows: list[dict[str, Any]]
  statuses: dict[str, str]
  orphaned: set[str]

  def is_live(self, row: Mapping[str, Any]) -> bool:
    """A row on an ACTIVE connection, enabled: the live claim on that physical account."""
    cid = _id(row.get("bank_connection_id"))
    return bool(row.get("enabled")) and cid is not None and self.statuses.get(cid) == "active"

  def is_released(self, row: Mapping[str, Any]) -> bool:
    """A row no connection holds a claim on any more: no bank_connection_id, or a REVOKED connection."""
    cid = _id(row.get("bank_connection_id"))
    return cid is None or self.statuses.get(cid) == "revoked"


async def load_cash_account_topology(session: AsyncSession, company_id: UUID | str) -> CashAccountTopology | None:
  """The topology, or None when the row lookup fails. A failed connection lookup degrades to "no connection is known
  to be active": nothing is orphaned and no row ranks as live."""
  try:
    async with session.begin_nested():
      rows = [dict(r) for r in (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c"), {"c": company_id})).mappings().all()]
  except DBAPIError as e:
    log.warning("cash_accounts topology lookup failed", companyId=str(company_id), error=_db_message(e))
    return None
  for row in rows:
    row["id"] = str(row["id"])
    row["bank_connection_id"] = _id(row.get("bank_connection_id"))
  connection_ids = list(dict.fromkeys(r["bank_connection_id"] for r in rows if r["bank_connection_id"] is not None))
  statuses = await _connection_statuses(session, company_id, connection_ids)
  topology = CashAccountTopology(rows=rows, statuses=statuses, orphaned=set())
  live_by_account: dict[str, dict[str, Any]] = {}
  for row in rows:
    key = physical_account_key(row)
    if key and topology.is_live(row):
      live_by_account[key] = row
  for row in rows:
    if topology.is_live(row):
      continue
    key = physical_account_key(row)
    if not key:
      continue
    live = live_by_account.get(key)
    if live and live["ledger_account"] != row["ledger_account"]:
      topology.orphaned.add(row["ledger_account"])
  return topology


def _twin_ledgers_of(topology: CashAccountTopology, own: Mapping[str, Any] | None, settlement_account: str) -> set[str]:
  """Ledgers of the OTHER rows representing the same physical account as `own`, whatever their liveness."""
  twins: set[str] = set()
  own_key = physical_account_key(own) if own else None
  if not own or not own_key:
    return twins
  for row in topology.rows:
    if row["id"] == own["id"] or row["ledger_account"] == settlement_account:
      continue
    if physical_account_key(row) != own_key:
      continue
    twins.add(row["ledger_account"])
  return twins


@dataclass(frozen=True, slots=True)
class CounterLegContext:
  """Ledger of the transaction's own cash_accounts row (None when unknown), and the other ledgers of the same physical
  account (same IBAN, same currency)."""

  settlement_ledger: str | None
  twins: AbstractSet[str]


@dataclass(slots=True)
class CounterLegTopology:
  """`orphaned`: ledgers that must never be PROPOSED or accepted as a counter leg; `context_for(cash_account_id)`."""

  orphaned: AbstractSet[str]
  _topology: CashAccountTopology
  _cache: dict[str, CounterLegContext]

  def context_for(self, cash_account_id: Any) -> CounterLegContext:
    if not cash_account_id:
      return CounterLegContext(None, frozenset())
    key = str(cash_account_id)
    cached = self._cache.get(key)
    if cached is not None:
      return cached
    own = next((row for row in self._topology.rows if row["id"] == key), None)
    context = (
      CounterLegContext(own["ledger_account"], _twin_ledgers_of(self._topology, own, own["ledger_account"])) if own else CounterLegContext(None, frozenset())
    )
    self._cache[key] = context
    return context


async def load_counter_leg_topology(session: AsyncSession, company_id: UUID | str) -> CounterLegTopology | None:
  """loadCounterLegTopology (src/lib/cash-accounts/service.ts, ported early by banking.api.02 for
  POST /transactions/suggest-categories): one topology load for a batch of transactions, exposing the twin and orphan
  rules guard_counter_legs applies at commit. A learned 19xx leg that is a twin of the transaction's own row is that
  account's stale BANK leg (rewrite it to the settlement ledger, never withhold); only a true counter-position orphan
  disqualifies a suggestion. None when the lookup fails (nothing is withheld)."""
  topology = await load_cash_account_topology(session, company_id)
  if not topology:
    return None
  return CounterLegTopology(orphaned=topology.orphaned, _topology=topology, _cache={})


async def find_pairable_cash_account_by_iban(
  session: AsyncSession, company_id: UUID | str, iban: str, opts: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
  """The one enabled, non-orphaned cash account an own-account transfer may pair with by (normalized) IBAN;
  `{"excludeCashAccountId": id}` names the transaction's own account (its same-currency rows on that IBAN never
  pair). None when nothing, or more than one candidate, survives."""
  wanted = normalize_iban(iban)
  if not wanted:
    return None
  topology = await load_cash_account_topology(session, company_id)
  if not topology:
    return None
  on_iban = [r for r in topology.rows if normalize_iban(r.get("iban")) == wanted]
  if not on_iban:
    return None
  own_id = _id((opts or {}).get("excludeCashAccountId"))
  own = next((r for r in on_iban if r["id"] == own_id), None) if own_id else None
  rows = [r for r in on_iban if r["enabled"] and r["id"] != own_id and r["ledger_account"] not in topology.orphaned]
  if own:
    own_currency = currency_key(own.get("currency"))
    rows = [r for r in rows if currency_key(r.get("currency")) != own_currency]
  if not rows:
    return None
  if len(rows) > 1:
    log.warning(
      "several pairable cash accounts share the counterparty IBAN: not pairing", companyId=str(company_id), ledgers=[r["ledger_account"] for r in rows]
    )
    return None
  return rows[0]


def _describe_siblings_from_topology(topology: CashAccountTopology, own_row: Mapping[str, Any]) -> dict[str, Any]:
  def to_sibling(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "id": row["id"],
      "ledger_account": row["ledger_account"],
      "currency": row.get("currency"),
      "live": topology.is_live(row),
      "released": topology.is_released(row),
    }

  own = to_sibling(own_row)
  wanted = normalize_iban(own_row.get("iban"))
  if not wanted:
    return {"own": own, "siblings": []}
  own_currency = currency_key(own_row.get("currency"))
  seen: set[str] = set()
  siblings: list[dict[str, Any]] = []
  for row in topology.rows:
    if row["id"] == own_row["id"] or row["ledger_account"] == own_row["ledger_account"]:
      continue
    # A row the user deselected is never a destination.
    if not row["enabled"]:
      continue
    if normalize_iban(row.get("iban")) != wanted or currency_key(row.get("currency")) != own_currency:
      continue
    if row["ledger_account"] in seen:
      continue
    seen.add(row["ledger_account"])
    siblings.append(to_sibling(row))
  return {"own": own, "siblings": siblings}


async def describe_cash_account_siblings(session: AsyncSession, company_id: UUID | str, cash_account_id: str) -> dict[str, Any] | None:
  """The transaction's own row plus the OTHER enabled rows carrying the same (IBAN, currency): `{own, siblings}`
  with `{id, ledger_account, currency, live, released}` each. None when the row is missing or a lookup fails."""
  topology = await load_cash_account_topology(session, company_id)
  if not topology:
    return None
  own_row = next((r for r in topology.rows if r["id"] == str(cash_account_id)), None)
  if not own_row:
    return None
  return _describe_siblings_from_topology(topology, own_row)


def should_repoint_to_sibling(described: Mapping[str, Any], sibling: Mapping[str, Any]) -> bool:
  """Move onto a live sibling always; onto a dead one only when the own row is released and no sibling is live."""
  if sibling["live"]:
    return True
  if not described["own"]["released"]:
    return False
  return not any(row["live"] for row in described["siblings"])


def find_orphaned_counter_ledger(accounts: Iterable[str | None], settlement_account: str, orphaned_ledgers: AbstractSet[str]) -> str | None:
  """The first 19xx account (other than the settlement account) in the orphaned set, or None."""
  for account in accounts:
    if not account or account == settlement_account:
      continue
    if not _CASH_LEDGER.search(account):
      continue
    if account in orphaned_ledgers:
      return account
  return None


async def guard_counter_legs(
  session: AsyncSession, company_id: UUID | str, mapping_result: dict[str, Any], settlement_account: str, settlement_cash_account_id: Any
) -> dict[str, Any]:
  """Commit-time guard of every categorize path: a 19xx counter leg that is a twin of the settlement row is
  rewritten to the settlement account (refused when that books the account against itself); a remaining orphaned
  19xx counter leg is refused. `{mappingResult, refusedLedger, currencyLegs}`: currencyLegs are the counter legs
  (`{account_number, currency}`) on a cash account kept in another currency (an own transfer to or from it), whose lines
  are booked in kronor only, so a door can say so."""

  def is_counter_cash_leg(a: Any) -> bool:
    return bool(a) and a != settlement_account and bool(_CASH_LEDGER.search(a))

  def legs_of(result: Mapping[str, Any]) -> list[str]:
    return [
      a
      for a in [result.get("debit_account"), result.get("credit_account"), *[ln.get("account_number") for ln in result.get("vat_lines") or []]]
      if is_counter_cash_leg(a)
    ]

  legs = legs_of(mapping_result)
  if not legs:
    return {"mappingResult": mapping_result, "refusedLedger": None, "currencyLegs": []}
  topology = await load_cash_account_topology(session, company_id)
  if not topology:
    return {"mappingResult": mapping_result, "refusedLedger": None, "currencyLegs": []}
  own_id = _id(settlement_cash_account_id)
  own = next((r for r in topology.rows if r["id"] == own_id), None) if own_id else None
  twins = _twin_ledgers_of(topology, own, settlement_account)

  result = mapping_result
  rewritten_twin = next((leg for leg in legs if leg in twins), None)
  if rewritten_twin:

    def rewrite(a: Any) -> Any:
      return settlement_account if a in twins else a

    result = {
      **mapping_result,
      "debit_account": rewrite(mapping_result.get("debit_account")),
      "credit_account": rewrite(mapping_result.get("credit_account")),
      "vat_lines": [{**ln, "account_number": rewrite(ln.get("account_number"))} for ln in mapping_result.get("vat_lines") or []],
    }
    if result["debit_account"] == settlement_account and result["credit_account"] == settlement_account:
      return {"mappingResult": mapping_result, "refusedLedger": rewritten_twin, "currencyLegs": []}

  remaining = legs_of(result)
  orphaned = find_orphaned_counter_ledger(remaining, settlement_account, topology.orphaned)
  currency_legs: list[dict[str, str]] = []
  for account in dict.fromkeys(remaining):
    currencies = {(r["currency"] if r.get("currency") is not None else "SEK").upper() for r in topology.rows if r["ledger_account"] == account}
    if len(currencies) == 1:
      (currency,) = currencies
      if not is_kronor_currency(currency):
        currency_legs.append({"account_number": account, "currency": currency})
  return {"mappingResult": result, "refusedLedger": orphaned, "currencyLegs": currency_legs}


async def guard_booked_counter_lines(
  session: AsyncSession, company_id: UUID | str, account_numbers: Sequence[str], settlement_cash_account_id: Any
) -> dict[str, Any]:
  """Line-level guard of the free-form booking dialog: `{refusedLedger, repointCashAccountId}`. Two or more 19xx
  ledgers including the own one: a twin or orphaned counter line is refused. A single foreign 19xx line that is a
  twin of the own row: re-point the row there when shouldRepointToSibling says so, else refuse."""
  clean = {"refusedLedger": None, "repointCashAccountId": None}
  cash_legs = list(dict.fromkeys(a for a in account_numbers if _CASH_LEDGER.search(a)))
  own_id = _id(settlement_cash_account_id)
  if not cash_legs or not own_id:
    return clean

  if len(cash_legs) == 1:
    try:
      async with session.begin_nested():
        own_rows = (
          await session.execute(
            text("SELECT ledger_account FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": own_id, "c": company_id}
          )
        ).all()
    except DBAPIError as e:
      log.warning("cash_accounts own-row lookup failed", companyId=str(company_id), error=_db_message(e))
      return clean
    own_ledger = own_rows[0].ledger_account if len(own_rows) == 1 else None
    if not own_ledger or own_ledger == cash_legs[0]:
      return clean
    topology = await load_cash_account_topology(session, company_id)
    own = next((r for r in topology.rows if r["id"] == own_id), None) if topology else None
    if not topology or not own:
      return clean
    if cash_legs[0] not in _twin_ledgers_of(topology, own, own_ledger):
      return clean
    described = _describe_siblings_from_topology(topology, own)
    sibling = next((r for r in described["siblings"] if r["ledger_account"] == cash_legs[0]), None)
    if sibling and should_repoint_to_sibling(described, sibling):
      return {"refusedLedger": None, "repointCashAccountId": sibling["id"]}
    return {"refusedLedger": cash_legs[0], "repointCashAccountId": None}

  topology = await load_cash_account_topology(session, company_id)
  if not topology:
    return clean
  own = next((r for r in topology.rows if r["id"] == own_id), None)
  if not own:
    return clean
  settlement_account = own["ledger_account"]
  if settlement_account not in cash_legs:
    return clean
  twins = _twin_ledgers_of(topology, own, settlement_account)
  counter_legs = [a for a in cash_legs if a != settlement_account]
  twin = next((a for a in counter_legs if a in twins), None)
  if twin:
    return {"refusedLedger": twin, "repointCashAccountId": None}
  return {"refusedLedger": find_orphaned_counter_ledger(counter_legs, settlement_account, topology.orphaned), "repointCashAccountId": None}


async def resolve_default_cash_account(
  session: AsyncSession, company_id: UUID | str, currency: str, bank_connection_id: UUID | str | None = None
) -> dict[str, str] | None:
  """resolveDefaultCashAccount: the account a row created without naming one belongs to, `{id, ledger_account}`: the
  company's only enabled bank account in the currency, else the primary among them (crm#1171). Bank accounts only: a
  card never takes such a row and never makes the only bank account ambiguous. A failed read answers None (the row
  stays unassigned, as before) rather than failing the write it rides along with."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            SELECT id, ledger_account, is_primary, bank_connection_id FROM cash_accounts
            WHERE company_id = :c AND enabled = true AND kind = 'bank' AND currency = :currency
          """),
          {"c": company_id, "currency": currency.upper()},
        )
      ).all()
  except DBAPIError as err:
    log.warning("resolveDefaultCashAccount lookup failed; row stays unassigned", companyId=str(company_id), currency=currency, error=str(err.orig))
    return None
  candidates = [r for r in rows if str(r.bank_connection_id) == str(bank_connection_id)] if bank_connection_id else rows
  picked = candidates[0] if len(candidates) == 1 else next((r for r in candidates if r.is_primary is True), None)
  return {"id": str(picked.id), "ledger_account": picked.ledger_account} if picked else None
