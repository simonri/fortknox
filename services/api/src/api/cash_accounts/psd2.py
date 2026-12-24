"""The PSD2 half of src/lib/cash-accounts/service.ts that the Enable Banking callback needs, ported early by
banking.api.01 (EXECUTOR step 5): resolvePsd2LedgerAccount, allocatePsd2LedgerAccount, ledgersWithPostedLines,
pickKeeper, and the promote_psd2_cash_account and set_cash_account_primary RPCs (db_objects: banking,
python_service), statement for statement in the caller's transaction.

The RPCs' `RAISE EXCEPTION ... USING ERRCODE` are CashAccountRpcError(message, SQLSTATE). jsonb values are handled
as Python values; `jtext` is the `->>` operator.
"""

import json
import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.cash_accounts.ledger_slots import bank_ledger_name, physical_account_key
from api.cash_accounts.manage import CashAccountRpcError, cash_account_refusal_detail, cash_account_retirement_dependencies
from api.cash_accounts.twins import ledgers_with_posted_lines, pick_keeper
from api.companies.permissions import user_is_company_admin
from api.sie import service as sie_service
from api.transactions.bank_booking_state import lock_cash_account_booking_state

log = structlog.get_logger("cash-accounts")

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
# Postgres's \s (en_US.utf8, libc). Python's also matches U+0085, U+001C-U+001F and the no-break spaces.
_PG_WS = re.compile("[\\t\\n\\v\\f\\r \\u1680\\u2000-\\u2006\\u2008-\\u200a\\u2028\\u2029\\u205f\\u3000]")
_PAYEE_TIES = frozenset({"invoice-configuration", "invoice-default"})
_PAYEE_COLUMNS = (
  "payee_iban",
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "bic",
  "bank_code",
  "foreign_account_number",
)


def jtext(value: Any) -> str | None:
  """jsonb `->>`: a string as itself, null (or a missing key) as None, anything else as its JSON text."""
  if value is None:
    return None
  if isinstance(value, str):
    return value
  if isinstance(value, bool):
    return "true" if value else "false"
  return json.dumps(value, separators=(", ", ": "))


def niban(value: Any) -> str | None:
  """nullif(upper(regexp_replace(x, '\\s', '', 'g')), ''): SQL's normalize_iban."""
  raw = jtext(value)
  if raw is None:
    return None
  return _PG_WS.sub("", raw).upper() or None


def nospace(value: Any) -> str | None:
  """nullif(regexp_replace(x, '\\s', '', 'g'), '')."""
  raw = jtext(value)
  if raw is None:
    return None
  return _PG_WS.sub("", raw) or None


def upper_or_none(value: Any) -> str | None:
  raw = jtext(value)
  return raw.upper() if raw is not None else None


def jbool(value: Any) -> bool | None:
  """(x->>'k')::boolean."""
  raw = jtext(value)
  if raw is None:
    return None
  lowered = raw.strip().lower()
  if lowered in ("t", "true", "y", "yes", "on", "1"):
    return True
  if lowered in ("f", "false", "n", "no", "off", "0"):
    return False
  raise CashAccountRpcError(f'invalid input syntax for type boolean: "{raw}"', "22P02")


def as_array(value: Any) -> list[Any]:
  """A jsonb value read as jsonb_array_elements would: a list, else nothing (a non-array raises in SQL; callers
  validate first)."""
  if isinstance(value, str):
    value = json.loads(value)
  return list(value) if isinstance(value, list) else []


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), dict(params))).mappings().all()]


async def _row(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  found = (await session.execute(text(sql), dict(params))).mappings().first()
  return dict(found) if found is not None else None


async def set_cash_account_primary(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> None:
  """The set_cash_account_primary(p_company_id, p_cash_account_id) RPC."""
  await lock_cash_account_booking_state(session, company_id)
  if await _row(session, "SELECT 1 AS x FROM cash_accounts WHERE id = :id AND company_id = :c", {"id": cash_account_id, "c": company_id}) is None:
    raise CashAccountRpcError("cash_account not found for company", "P0001")
  await session.execute(
    text("UPDATE cash_accounts SET is_primary = false WHERE company_id = :c AND is_primary = true AND id <> :id"), {"c": company_id, "id": cash_account_id}
  )
  await session.execute(text("UPDATE cash_accounts SET is_primary = true WHERE company_id = :c AND id = :id"), {"c": company_id, "id": cash_account_id})


def _uuid_or_none(value: Any) -> str | None:
  raw = jtext(value)
  if raw is None or raw == "":
    return None
  try:
    return str(UUID(raw))
  except ValueError as e:
    raise CashAccountRpcError(f'invalid input syntax for type uuid: "{raw}"', "22P02") from e


async def _payee_may_move(session: AsyncSession, company_id: str, ledger: str, target: str) -> bool:
  """Whether the payee details of the account's own row may move onto the keeper `target`: the ledger can be printed as
  payee (BAS 1920-1999), the caller may change the payee (no signed-in user, or an owner/admin: the rule of the
  cash_accounts_payee_admin_only trigger) and the keeper has no payee details or default of its own."""
  if not re.fullmatch(r"19[2-9][0-9]", ledger):
    return False
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  if actor is not None and not await user_is_company_admin(session, UUID(company_id)):
    return False
  return _PAYEE_TIES.isdisjoint(await cash_account_retirement_dependencies(session, company_id, target) or [])


async def _carry_payee(session: AsyncSession, company_id: str, retired_id: str, target: str) -> None:
  params = {"c": company_id, "rid": retired_id, "target": target}
  await session.execute(
    text(f"""UPDATE cash_accounts t SET invoice_payee = s.invoice_payee, {", ".join(f"{column} = s.{column}" for column in _PAYEE_COLUMNS)}
              FROM cash_accounts s
             WHERE t.company_id = :c AND t.id = :target AND s.company_id = :c AND s.id = :rid"""),
    params,
  )
  # Before the row lets go of the flag: clearing it drops the defaults it still holds.
  await session.execute(text("UPDATE invoice_payee_defaults SET cash_account_id = :target WHERE company_id = :c AND cash_account_id = :rid"), params)
  await session.execute(
    text(f"""UPDATE cash_accounts SET invoice_payee = false, {", ".join(f"{column} = NULL" for column in _PAYEE_COLUMNS)}
             WHERE company_id = :c AND id = :rid"""),
    params,
  )


async def promote_psd2_cash_account(
  session: AsyncSession, company_id: UUID | str, payload: Mapping[str, Any], retire_cash_account_ids: Sequence[str] = ()
) -> dict[str, Any]:
  """The promote_psd2_cash_account(p_company_id, p_input, p_retire_cash_account_ids) RPC: binds a PSD2 provider
  account (bank_connection_id, external_uid, expected_session_id, currency, ledger_account, iban, bban, name, enabled,
  reuse_cash_account_id, user_chosen_ledger, balances) to its cash account, retiring the listed twins and the account's previous own row.
  Returns `{cashAccountId, moved, retired}`."""
  p = dict(payload) if isinstance(payload, Mapping) else None
  c = str(company_id) if company_id is not None else None
  connection_id = _uuid_or_none(p.get("bank_connection_id")) if p is not None else None
  uid = (jtext(p.get("external_uid")) or None) if p is not None else None
  currency = upper_or_none(p.get("currency")) if p is not None else None
  ledger = jtext(p.get("ledger_account")) if p is not None else None
  iban = niban(p.get("iban")) if p is not None else None
  reuse = _uuid_or_none(p.get("reuse_cash_account_id")) if p is not None else None
  # Set by save_bank_account_selection_rpc only: the user picked this ledger for the account in the bank picker. Every
  # other caller keeps the strict rules.
  user_chosen = p is not None and p.get("user_chosen_ledger") is True
  if (
    p is None
    or c is None
    or connection_id is None
    or uid is None
    or currency is None
    or not re.fullmatch(r"[A-Z]{3}", currency)
    or ledger is None
    or not re.fullmatch(r"[0-9]{4}", ledger)
  ):
    raise CashAccountRpcError("CASH_ACCOUNT_PROMOTION_INVALID_INPUT", "22023")

  # Identity writers serialize per company. Connection-before-cash matches the bank insertion RPC.
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  connection = await _row(session, "SELECT * FROM bank_connections WHERE company_id = :c AND id = :id", {"c": c, "id": connection_id})
  if (
    connection is None
    or connection["status"] not in ("active", "error", "pending_selection")
    or connection["superseded_by"] is not None
    or connection["session_id"] is None
  ):
    raise CashAccountRpcError("CASH_ACCOUNT_CONNECTION_CHANGED", "PT409")
  if "expected_session_id" in p and connection["session_id"] != jtext(p.get("expected_session_id")):
    raise CashAccountRpcError("CASH_ACCOUNT_SESSION_CHANGED", "PT409")
  entries = [a for a in as_array(connection["accounts_data"]) if isinstance(a, dict) and jtext(a.get("uid")) == uid]
  entry = entries[-1] if entries else None
  if (
    len(entries) != 1
    or upper_or_none(entry.get("currency") if entry else None) != currency
    or (entry is not None and (jtext(entry.get("iban")) or None) is not None and niban(entry.get("iban")) != iban)
  ):
    raise CashAccountRpcError("CASH_ACCOUNT_IDENTITY_CHANGED", "PT409")

  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  holder = await _row(session, "SELECT * FROM cash_accounts WHERE company_id = :c AND ledger_account = :l", {"c": c, "l": ledger})
  own = await _row(
    session, "SELECT * FROM cash_accounts WHERE company_id = :c AND bank_connection_id = :b AND external_uid = :u", {"c": c, "b": connection_id, "u": uid}
  )
  holder_id = str(holder["id"]) if holder else None
  own_id = str(own["id"]) if own else None

  if reuse is not None and holder_id != reuse:
    raise CashAccountRpcError("CASH_ACCOUNT_KEEPER_CHANGED", "PT409")
  if holder is not None:
    row_iban = niban(holder["iban"])
    if holder["currency"] != currency or (row_iban is not None and row_iban != iban):
      raise CashAccountRpcError("CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT", "23514", await cash_account_refusal_detail(session, c, str(holder_id), ledger))
    if holder["bank_connection_id"] is not None and holder_id != own_id and holder_id != reuse:
      revoked = await _row(
        session,
        "SELECT 1 AS x FROM bank_connections b WHERE b.company_id = :c AND b.id = :b AND b.status = 'revoked'",
        {"c": c, "b": holder["bank_connection_id"]},
      )
      if revoked is None:
        raise CashAccountRpcError("CASH_ACCOUNT_LEDGER_CLAIMED", "23505", await cash_account_refusal_detail(session, c, str(holder_id), ledger))
    target = holder_id
  elif own is not None:
    # Changing the BAS number on an existing row would change the meaning of its historical bindings.
    in_use = await _row(session, "SELECT 1 AS x FROM transactions WHERE company_id = :c AND cash_account_id = :id LIMIT 1", {"c": c, "id": own_id})
    deps = await cash_account_retirement_dependencies(session, c, own_id)
    posted = await _row(
      session,
      """SELECT 1 AS x FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
          WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = :l LIMIT 1""",
      {"c": c, "l": own["ledger_account"]},
    )
    if in_use is not None or (deps is not None and len(deps) > 0) or posted is not None:
      raise CashAccountRpcError("CASH_ACCOUNT_LEDGER_IN_USE", "23514")
    target = own_id
  else:
    target = str(
      (
        await session.execute(
          text("""INSERT INTO cash_accounts(company_id, bank_connection_id, external_uid, currency, ledger_account, iban)
                  VALUES (:c, :b, :u, :cur, :l, :iban) RETURNING id"""),
          {"c": c, "b": connection_id, "u": uid, "cur": currency, "l": ledger, "iban": jtext(p.get("iban"))},
        )
      ).scalar_one()
    )

  retire_ids = sorted({str(i) for i in [*retire_cash_account_ids, own_id] if i is not None and str(i) != target})
  if retire_ids:
    present = {
      str(r["id"])
      for r in await _rows(session, "SELECT id FROM cash_accounts WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))", {"c": c, "ids": retire_ids})
    }
    if any(i not in present for i in retire_ids):
      raise CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_CHANGED", "PT409")
  # Lock every source transaction before evaluating any anchor predicate.
  await session.execute(
    text("SELECT 1 FROM transactions WHERE company_id = :c AND cash_account_id = ANY(:ids) ORDER BY id FOR UPDATE").bindparams(_IDS),
    {"c": c, "ids": retire_ids},
  )
  moved = 0
  primary = False
  retirement: list[dict[str, Any]] = []
  retired_rows = await _rows(
    session, "SELECT * FROM cash_accounts WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id", {"c": c, "ids": retire_ids}
  )
  for retired in retired_rows:
    rid = str(retired["id"])
    retired_iban = niban(retired["iban"])
    # The account's own row (same connection and uid) is the account itself. When the user picked the ledger it only has
    # to pass the keeper rule (no IBAN, or the same one), so an account without an IBAN can move as well.
    user_moves_own = user_chosen and rid == own_id
    other_account = (retired_iban is not None and retired_iban != iban) if user_moves_own else (iban is None or retired_iban != iban)
    if retired["currency"] != currency or other_account:
      raise CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_IDENTITY_CONFLICT", "23514", await cash_account_refusal_detail(session, c, str(rid), ledger))
    deps = await cash_account_retirement_dependencies(session, c, rid) or []
    carry_payee = False
    if user_moves_own:
      # A sign-off is append-only history: it never holds back a move the user asked for and stays, unchanged, under the
      # retired row's key. Reconciliation attachments and issued invoices naming the row still refuse.
      deps = [d for d in deps if d != "reconciliation"]
      # The payee details and the payee default describe this bank account, so they move with it onto the keeper.
      if not _PAYEE_TIES.isdisjoint(deps) and await _payee_may_move(session, c, ledger, target):
        deps = [d for d in deps if d not in _PAYEE_TIES]
        carry_payee = True
    if deps:
      raise CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES", "23514", await cash_account_refusal_detail(session, c, str(rid), ledger, deps))
    if rid != own_id:
      live = await _row(
        session,
        """SELECT 1 AS x FROM bank_connections b, LATERAL jsonb_array_elements(b.accounts_data) a
            WHERE b.company_id = :c AND b.id = :b AND b.status IN ('active', 'error', 'pending_selection') AND b.superseded_by IS NULL
              AND a->>'uid' = :u LIMIT 1""",
        {"c": c, "b": retired["bank_connection_id"], "u": retired["external_uid"]},
      )
      if live is not None:
        raise CashAccountRpcError("CASH_ACCOUNT_RETIREMENT_STILL_LIVE", "23514", await cash_account_refusal_detail(session, c, str(rid), ledger))
    primary = primary or bool(retired["is_primary"])
    if carry_payee:
      await _carry_payee(session, c, rid, target)
    count = (
      await session.execute(
        text("""UPDATE transactions t SET cash_account_id = :target
                 WHERE t.company_id = :c AND t.cash_account_id = :rid AND public.cash_transaction_is_movable(:c, t.id)"""),
        {"target": target, "c": c, "rid": rid},
      )
    ).rowcount
    moved += count
    if retired["bank_connection_id"] is None:
      outcome = "kept-manual"
    elif await _row(session, "SELECT 1 AS x FROM transactions WHERE company_id = :c AND cash_account_id = :rid LIMIT 1", {"c": c, "rid": rid}) is not None:
      await session.execute(
        text("UPDATE cash_accounts SET bank_connection_id = NULL, external_uid = NULL WHERE company_id = :c AND id = :rid"), {"c": c, "rid": rid}
      )
      outcome = "demoted-to-manual"
    else:
      await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c AND id = :rid"), {"c": c, "rid": rid})
      outcome = "deleted"
    retirement.append({"id": rid, "ledger_account": retired["ledger_account"], "outcome": outcome, "moved": count})

  enabled = jbool(p.get("enabled"))
  updated = await session.execute(
    text("""UPDATE cash_accounts c SET
              bank_connection_id = :b, external_uid = :u, currency = :cur, ledger_account = :l,
              iban = coalesce(:iban, c.iban), bban = coalesce(nullif(:bban, ''), c.bban),
              name = coalesce(:name, c.name), enabled = coalesce(:enabled, c.enabled), source = :source
             WHERE c.company_id = :c AND c.id = :target"""),
    {
      "b": connection_id,
      "u": uid,
      "cur": currency,
      "l": ledger,
      "iban": jtext(p.get("iban")),
      "bban": jtext(p.get("bban")),
      "name": jtext(p.get("name")),
      "enabled": enabled,
      "source": connection["aggregator"],
      "c": c,
      "target": target,
    },
  )
  if updated.rowcount == 0:
    raise CashAccountRpcError("CASH_ACCOUNT_KEEPER_CHANGED", "PT409")
  # A stale configuration response must not replace a newer balance.
  if jtext(p.get("balance_updated_at")):
    await session.execute(
      text("""UPDATE cash_accounts c SET
                balance = CASE WHEN :has_balance THEN CAST(CAST(:balance AS text) AS numeric) ELSE c.balance END,
                available_balance = CASE WHEN :has_available THEN CAST(CAST(:available AS text) AS numeric) ELSE c.available_balance END,
                balance_updated_at = CAST(CAST(:at AS text) AS timestamptz)
               WHERE c.company_id = :c AND c.id = :target
                 AND (c.balance_updated_at IS NULL OR c.balance_updated_at <= CAST(CAST(:at AS text) AS timestamptz))"""),
      {
        "has_balance": "balance" in p,
        "balance": jtext(p.get("balance")),
        "has_available": "available_balance" in p,
        "available": jtext(p.get("available_balance")),
        "at": jtext(p.get("balance_updated_at")),
        "c": c,
        "target": target,
      },
    )
  if primary:
    await set_cash_account_primary(session, c, target)
  await session.execute(
    text("""UPDATE bank_connections b SET accounts_data = (
              SELECT jsonb_agg(CASE WHEN a->>'uid' = :u THEN a || jsonb_build_object('ledger_account', CAST(:l AS text), 'enabled', c.enabled) ELSE a END
                               ORDER BY n)
                FROM jsonb_array_elements(b.accounts_data) WITH ORDINALITY x(a, n)
                CROSS JOIN cash_accounts c WHERE c.company_id = :c AND c.id = :target)
             WHERE b.company_id = :c AND b.id = :b"""),
    {"u": uid, "l": ledger, "c": c, "target": target, "b": connection_id},
  )
  return {"cashAccountId": target, "moved": moved, "retired": retirement}


async def allocate_psd2_ledger_account(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any]) -> str | None:
  """allocatePsd2LedgerAccount: a free ledger slot for a new PSD2 account; outside prepareOnly the slot is also
  created in the chart (BAS name, else `Bankkonto <CUR>`)."""
  from api.cash_accounts.service import find_free_ledger_account

  ledger = await find_free_ledger_account(
    session,
    company_id,
    input_["currency"],
    input_.get("exclude") or set(),
    strict_reads=bool(input_.get("prepareOnly")),
    iban=input_.get("iban"),
    bban=input_.get("bban"),
    consent=input_.get("consent"),
  )
  if not ledger:
    return None
  if input_.get("prepareOnly"):
    return ledger
  reference = get_bas_reference(ledger)
  name = reference["account_name"] if reference is not None else bank_ledger_name(input_["currency"])
  sync = await sie_service.sync_mapped_accounts(
    session,
    company_id,
    user_id,
    [
      {
        "sourceAccount": ledger,
        "sourceName": name,
        "targetAccount": ledger,
        "targetName": name,
        "confidence": 1,
        "matchType": "exact",
        "isOverride": False,
      }
    ],
    False,
  )
  if sync.get("error"):
    log.error("allocatePsd2LedgerAccount chart sync failed", companyId=str(company_id), ledger=ledger, error=sync.get("error"))
    return None
  return ledger


async def resolve_psd2_ledger_account(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any] | None:
  """resolvePsd2LedgerAccount: the BAS account a PSD2 account books to, IBAN first (a known (IBAN, currency) keeps
  its ledger and cash row), else a freshly allocated slot. `input_`: {iban, bban, currency, consent, accountName, exclude,
  prepareOnly}; `consent` is every account the caller places from the same consent, this one included: the seeded row then
  goes to the account its onboarding payment details name, whichever order the bank lists them in. Returns
  `{ledgerAccount, reuseCashAccountId, source}`, None when allocation fails."""
  exclude: AbstractSet[str] = input_.get("exclude") or set()
  prepare_only = bool(input_.get("prepareOnly"))
  wanted = physical_account_key({"iban": input_.get("iban"), "currency": input_["currency"]})
  if wanted:
    data: list[dict[str, Any]] | None = None
    try:
      async with session.begin_nested():
        data = await _rows(
          session,
          "SELECT id, iban, currency, ledger_account, is_primary, created_at FROM cash_accounts WHERE company_id = :c AND iban IS NOT NULL",
          {"c": company_id},
        )
    except DBAPIError as e:
      if prepare_only:
        raise
      log.warning("resolvePsd2LedgerAccount iban lookup failed", companyId=str(company_id), error=str(e.orig))
    if data is not None:
      matches = [r for r in data if physical_account_key(r) == wanted and r["ledger_account"] not in exclude]
      match = matches[0] if matches else None
      if len(matches) > 1:
        posted: set[str] = set()
        try:
          async with session.begin_nested():
            posted = await ledgers_with_posted_lines(session, company_id, [r["ledger_account"] for r in matches])
        except DBAPIError as e:
          if prepare_only:
            raise
          log.warning("resolvePsd2LedgerAccount posted-lines lookup failed", companyId=str(company_id), error=str(e.orig))
        match = pick_keeper(matches, posted) or pick_keeper(matches, set())
      if match is not None:
        return {"ledgerAccount": match["ledger_account"], "reuseCashAccountId": str(match["id"]), "source": "iban"}

  allocated = await allocate_psd2_ledger_account(
    session,
    company_id,
    user_id,
    {
      "currency": input_["currency"],
      "iban": input_.get("iban"),
      "bban": input_.get("bban"),
      "consent": input_.get("consent"),
      "accountName": input_.get("accountName"),
      "exclude": exclude,
      "prepareOnly": prepare_only,
    },
  )
  if not allocated:
    return None
  return {"ledgerAccount": allocated, "reuseCashAccountId": None, "source": "allocated"}
