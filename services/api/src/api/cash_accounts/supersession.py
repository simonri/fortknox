"""One bank connection takes over from others of the same company: the ports of the supersede_bank_connections RPC (same
bank, same aggregator; moved here from api.open_banking.supersede, since the Open Payments bank feed is core and core never
imports api.open_banking) and of supersede_enable_banking_connection, the handover of an Enable Banking row to the Open
Payments row that now reads its accounts (db_objects: banking, python_service).

Both run in the caller's transaction, under the company's cash-account lock. A caller that carries on after a refusal runs
them in a savepoint.
"""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jtext, niban


def scope_currency(value: Any) -> str:
  """upper(coalesce(nullif(x->>'currency', ''), 'SEK'))."""
  return (jtext(value) or "SEK").upper()


def _has_iban(accounts: Sequence[Any]) -> bool:
  return any(isinstance(a, dict) and (niban(a.get("iban")) is not None) for a in accounts)


async def supersede_bank_connections(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  connection_id: UUID | str,
  expected_token: str | None,
  expected_session_id: str | None,
  preserve_scope_uids: Sequence[str] = (),
) -> dict[str, Any]:
  """The supersede_bank_connections RPC: park the same-bank, same-aggregator sibling rows of this company that cover one of the
  survivor's physical accounts (or, both sides without any IBAN, non-active ones), move their transactions to the
  survivor, release their cash accounts, carry explicit legacy dedup scopes and the initial-sync record. Returns
  `{superseded: [{id, session_id}], accounts, moved_transactions, released_cash_accounts}`."""
  from api.cash_accounts.configuration import bank_configuration_token

  c, cid = str(company_id), str(connection_id)
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"), {"c": c, "u": user_id}
    )
  ).first()
  if user_id is None or (actor is not None and str(user_id) != str(actor)) or member is None:
    raise CashAccountRpcError("BANK_SUPERSEDE_ACTOR_DENIED", "42501")
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  found = (await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = :id"), {"c": c, "id": cid})).mappings().first()
  if found is None:
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  survivor = dict(found)
  if (
    expected_token != await bank_configuration_token(session, c)
    or expected_session_id is None
    or survivor["session_id"] != expected_session_id
    or survivor["status"] not in ("active", "pending_selection")
    or survivor["superseded_by"] is not None
  ):
    raise CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")
  survivor_accounts = as_array(survivor["accounts_data"])
  survivor_uids = {jtext(a.get("uid")) for a in survivor_accounts if isinstance(a, dict)}
  if any(uid not in survivor_uids for uid in preserve_scope_uids):
    raise CashAccountRpcError("BANK_SUPERSEDE_INPUT_INVALID", "22023")

  # Keep the no-IBAN fallback only for non-active rows when neither side has any IBAN. Otherwise require a matching
  # physical account/currency; separate active logins at the same bank must remain separate.
  candidates = (
    (
      await session.execute(
        text("""SELECT * FROM bank_connections b
                 WHERE b.company_id = :c AND b.id <> :id AND b.bank_name = :bank AND b.provider = :provider AND b.aggregator = :aggregator
                   AND b.status IN ('active','expired','error','pending_selection') AND b.superseded_by IS NULL
                 ORDER BY b.id"""),
        {"c": c, "id": cid, "bank": survivor["bank_name"], "provider": survivor["provider"], "aggregator": survivor["aggregator"]},
      )
    )
    .mappings()
    .all()
  )
  survivor_keys = {(niban(a.get("iban")), scope_currency(a.get("currency"))) for a in survivor_accounts if isinstance(a, dict) and niban(a.get("iban"))}
  siblings: list[dict[str, Any]] = []
  for row in candidates:
    old = as_array(row["accounts_data"])
    shares = any((niban(a.get("iban")), scope_currency(a.get("currency"))) in survivor_keys for a in old if isinstance(a, dict) and niban(a.get("iban")))
    fallback = row["status"] != "active" and not _has_iban(old) and not _has_iban(survivor_accounts)
    if shares or fallback:
      siblings.append(dict(row))
  ids = [str(r["id"]) for r in siblings]
  superseded = [{"id": str(r["id"]), "session_id": r["session_id"]} for r in siblings]
  if not ids:
    return {"superseded": [], "accounts": survivor_accounts, "moved_transactions": 0, "released_cash_accounts": 0}
  await session.execute(
    text("SELECT 1 FROM transactions WHERE company_id = :c AND bank_connection_id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"), {"c": c, "ids": ids}
  )

  # Carry only explicit legacy scopes. A survivor's existing explicit scope wins; currency is part of identity;
  # conflicting donors require review.
  preserve = set(preserve_scope_uids or ())
  next_accounts: list[Any] = []
  for account in survivor_accounts:
    if not isinstance(account, dict):
      next_accounts.append(account)
      continue
    iban = niban(account.get("iban"))
    currency = scope_currency(account.get("currency"))
    scope = jtext(account.get("dedup_scope"))
    if iban is not None and jtext(account.get("uid")) not in preserve and (not scope or scope in (iban, jtext(account.get("uid")))):
      scopes = sorted(
        {
          jtext(a.get("dedup_scope"))
          for r in siblings
          for a in as_array(r["accounts_data"])
          if isinstance(a, dict) and niban(a.get("iban")) == iban and scope_currency(a.get("currency")) == currency and jtext(a.get("dedup_scope"))
        },
        key=lambda s: s.encode(),
      )
      if len(scopes) > 1:
        raise CashAccountRpcError("BANK_SUPERSEDE_SCOPE_AMBIGUOUS", "PT409")
      if len(scopes) == 1:
        account = {**account, "dedup_scope": scopes[0]}
    next_accounts.append(account)

  moved = (
    await session.execute(
      text("UPDATE transactions SET bank_connection_id = :id WHERE company_id = :c AND bank_connection_id = ANY(CAST(:ids AS uuid[]))"),
      {"id": cid, "c": c, "ids": ids},
    )
  ).rowcount
  released = (
    await session.execute(
      text("UPDATE cash_accounts SET bank_connection_id = NULL, external_uid = NULL WHERE company_id = :c AND bank_connection_id = ANY(CAST(:ids AS uuid[]))"),
      {"c": c, "ids": ids},
    )
  ).rowcount
  await session.execute(
    text("""UPDATE bank_connections SET status = 'revoked', session_id = NULL, oauth_state = NULL,
              oauth_origin = NULL, authorization_id = NULL, error_message = NULL,
              superseded_by = :id, superseded_at = clock_timestamp()
             WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"""),
    {"id": cid, "c": c, "ids": ids},
  )
  await session.execute(
    text("""WITH donor AS (
              SELECT * FROM bank_connections WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))
                AND initial_sync_completed_at IS NOT NULL ORDER BY initial_sync_completed_at DESC, id LIMIT 1
            ), last AS (
              SELECT max(last_synced_at) AS v FROM bank_connections WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))
            )
            UPDATE bank_connections b SET accounts_data = CAST(:next AS jsonb),
              last_synced_at = coalesce(b.last_synced_at, (SELECT v FROM last)),
              initial_sync_requested_from = CASE WHEN b.initial_sync_completed_at IS NULL AND d.id IS NOT NULL
                THEN d.initial_sync_requested_from ELSE b.initial_sync_requested_from END,
              initial_sync_returned_min_date = CASE WHEN b.initial_sync_completed_at IS NULL AND d.id IS NOT NULL
                THEN d.initial_sync_returned_min_date ELSE b.initial_sync_returned_min_date END,
              initial_sync_returned_max_date = CASE WHEN b.initial_sync_completed_at IS NULL AND d.id IS NOT NULL
                THEN d.initial_sync_returned_max_date ELSE b.initial_sync_returned_max_date END,
              initial_sync_lookback_days = CASE WHEN b.initial_sync_completed_at IS NULL AND d.id IS NOT NULL
                THEN d.initial_sync_lookback_days ELSE b.initial_sync_lookback_days END,
              initial_sync_completed_at = coalesce(b.initial_sync_completed_at, d.initial_sync_completed_at)
             FROM (SELECT 1) one LEFT JOIN donor d ON true
             WHERE b.company_id = :c AND b.id = :id"""),
    {"c": c, "ids": ids, "id": cid, "next": json.dumps(next_accounts)},
  )
  return {"superseded": superseded, "accounts": next_accounts, "moved_transactions": moved, "released_cash_accounts": released}


async def supersede_enable_banking_connection(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str | None, new_id: UUID | str, old_id: UUID | str
) -> dict[str, Any]:
  """The supersede_enable_banking_connection RPC: hand an Enable Banking row's transactions, cash-account claims and explicit
  dedup scopes over to the Open Payments row `new_id` and revoke it. Returns `{superseded: [{id, session_id}], accounts,
  moved_transactions, released_cash_accounts}`."""
  c, new, old = str(company_id), str(new_id), str(old_id)
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none()
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u AND role IN ('owner','admin','member')"), {"c": c, "u": user_id}
    )
  ).first()
  if user_id is None or (actor is not None and str(user_id) != str(actor)) or member is None:
    raise CashAccountRpcError("BANK_SUPERSEDE_ACTOR_DENIED", "42501")
  await session.execute(text("SELECT 1 FROM bank_connections WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  await session.execute(text("SELECT 1 FROM cash_accounts WHERE company_id = :c ORDER BY id FOR UPDATE"), {"c": c})
  rows = {
    str(row["id"]): dict(row)
    for row in (
      await session.execute(text("SELECT * FROM bank_connections WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"), {"c": c, "ids": [new, old]})
    ).mappings()
  }
  if new not in rows or old not in rows:
    raise CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
  taking, giving = rows[new], rows[old]
  if (
    new == old
    or taking["aggregator"] != "open_payments"
    or taking["status"] not in ("active", "pending_selection")
    or taking["superseded_by"] is not None
    or taking["session_id"] is None
    or giving["aggregator"] != "enable_banking"
    or giving["status"] == "revoked"
    or giving["superseded_by"] is not None
  ):
    raise CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")

  # The Enable Banking scope of the same physical account wins over the IBAN or uid default; an explicit custom scope on
  # the new row is kept.
  next_accounts: list[Any] = []
  given = [a for a in as_array(giving["accounts_data"]) if isinstance(a, dict)]
  for account in as_array(taking["accounts_data"]):
    if not isinstance(account, dict):
      next_accounts.append(account)
      continue
    iban = niban(account.get("iban"))
    scope = jtext(account.get("dedup_scope"))
    if iban is not None and (not scope or scope in (iban, jtext(account.get("uid")))):
      scopes = {
        jtext(a.get("dedup_scope"))
        for a in given
        if niban(a.get("iban")) == iban and scope_currency(a.get("currency")) == scope_currency(account.get("currency")) and jtext(a.get("dedup_scope"))
      }
      if len(scopes) > 1:
        raise CashAccountRpcError("BANK_SUPERSEDE_SCOPE_AMBIGUOUS", "PT409")
      if scopes:
        account = {**account, "dedup_scope": scopes.pop()}
    next_accounts.append(account)

  params = {"c": c, "new": new, "old": old}
  await session.execute(text("SELECT 1 FROM transactions WHERE company_id = :c AND bank_connection_id = :old ORDER BY id FOR UPDATE"), {"c": c, "old": old})
  moved = await session.execute(text("UPDATE transactions SET bank_connection_id = :new WHERE company_id = :c AND bank_connection_id = :old"), params)
  released = await session.execute(
    text("UPDATE cash_accounts SET bank_connection_id = NULL, external_uid = NULL WHERE company_id = :c AND bank_connection_id = :old"), {"c": c, "old": old}
  )
  await session.execute(
    text("""UPDATE bank_connections SET status = 'revoked', session_id = NULL, oauth_state = NULL,
              oauth_origin = NULL, authorization_id = NULL, error_message = NULL,
              superseded_by = :new, superseded_at = clock_timestamp()
             WHERE company_id = :c AND id = :old"""),
    params,
  )
  await session.execute(
    text("UPDATE bank_connections SET accounts_data = CAST(:next AS jsonb) WHERE company_id = :c AND id = :new"),
    {"c": c, "new": new, "next": json.dumps(next_accounts)},
  )
  return {
    "superseded": [{"id": old, "session_id": giving["session_id"]}],
    "accounts": next_accounts,
    "moved_transactions": moved.rowcount,
    "released_cash_accounts": released.rowcount,
  }
