"""Supersede sibling bank connections (port of src/extensions/general/enable-banking/lib/supersede.ts:
finishBankSupersession, and the supersede_bank_connections RPC it pairs with (db_objects: banking, python_service);
ported early by banking.api.01 for the Enable Banking callback), and supersedeSiblingConnections (banking.api.04).
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jtext, niban
from api.events.bus import event_bus
from api.events.types import BankConnectionSuperseded, event
from api.open_banking import session_revocation

log = structlog.get_logger("enable-banking/supersede")


def _currency_key(value: Any) -> str:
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
  """The supersede_bank_connections RPC: park the same-bank sibling rows of this company that cover one of the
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
                 WHERE b.company_id = :c AND b.id <> :id AND b.bank_name = :bank AND b.provider = :provider
                   AND b.status IN ('active','expired','error','pending_selection') AND b.superseded_by IS NULL
                 ORDER BY b.id"""),
        {"c": c, "id": cid, "bank": survivor["bank_name"], "provider": survivor["provider"]},
      )
    )
    .mappings()
    .all()
  )
  survivor_keys = {(niban(a.get("iban")), _currency_key(a.get("currency"))) for a in survivor_accounts if isinstance(a, dict) and niban(a.get("iban"))}
  siblings: list[dict[str, Any]] = []
  for row in candidates:
    old = as_array(row["accounts_data"])
    shares = any((niban(a.get("iban")), _currency_key(a.get("currency"))) in survivor_keys for a in old if isinstance(a, dict) and niban(a.get("iban")))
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
    currency = _currency_key(account.get("currency"))
    scope = jtext(account.get("dedup_scope"))
    if iban is not None and jtext(account.get("uid")) not in preserve and (not scope or scope in (iban, jtext(account.get("uid")))):
      scopes = sorted(
        {
          jtext(a.get("dedup_scope"))
          for r in siblings
          for a in as_array(r["accounts_data"])
          if isinstance(a, dict) and niban(a.get("iban")) == iban and _currency_key(a.get("currency")) == currency and jtext(a.get("dedup_scope"))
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
    {"c": c, "ids": ids, "id": cid, "next": _json(next_accounts)},
  )
  return {"superseded": superseded, "accounts": next_accounts, "moved_transactions": moved, "released_cash_accounts": released}


def _json(value: Any) -> str:
  import json

  return json.dumps(value)


def _receipt_valid(data: Any) -> bool:
  if not isinstance(data, dict) or not isinstance(data.get("superseded"), list) or not isinstance(data.get("accounts"), list):
    return False
  return all(
    isinstance(row, dict) and isinstance(row.get("id"), str) and (row.get("session_id") is None or isinstance(row.get("session_id"), str))
    for row in data["superseded"]
  )


async def supersede_sibling_connections(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Park siblings, repoint feed metadata, release claims and carry sync state through one checked transaction (the
  RPC, committed here as its own call was), then the provider work and events after it. `input_`: {companyId,
  userId, newConnectionId, bankName, newSessionId, newAccounts, preserveDedupScopeUids}. Returns `{supersededIds,
  accounts}`: the committed metadata, including any carried legacy dedup scope. A refused RPC raises with its code
  and nothing external runs."""
  from api.cash_accounts.configuration import read_bank_configuration

  snapshot = await read_bank_configuration(session, input_["companyId"], input_["newConnectionId"])
  async with session.begin_nested():
    data: Any = await supersede_bank_connections(
      session,
      input_["companyId"],
      input_["userId"],
      input_["newConnectionId"],
      snapshot["token"],
      input_.get("newSessionId"),
      list(input_.get("preserveDedupScopeUids") or []),
    )
  await session.commit()
  if not _receipt_valid(data):
    raise RuntimeError("Bank supersession receipt missing")
  superseded = data["superseded"]
  await finish_bank_supersession(session, {**input_, "bankName": snapshot["connection"]["bank_name"]}, superseded)
  return {"supersededIds": [row["id"] for row in superseded], "accounts": data["accounts"]}


async def finish_bank_supersession(session: AsyncSession, input_: Mapping[str, Any], superseded: Sequence[Mapping[str, Any]]) -> None:
  """External effects after the caller's transaction committed: revoke each superseded consent nobody holds any
  more, then emit bank_connection.superseded per sibling. `input_`: {companyId, userId, newConnectionId, bankName,
  newSessionId}."""
  sessions = list(dict.fromkeys(row["session_id"] for row in superseded if row.get("session_id") and row["session_id"] != input_.get("newSessionId")))
  for session_id in sessions:
    try:
      await session_revocation.revoke_unused_session(session, session_id)
    except Exception:
      log.warning("upstream consent cleanup was not confirmed after supersession", newConnectionId=input_.get("newConnectionId"))
  for sibling in superseded:
    try:
      await event_bus.emit(
        event(
          BankConnectionSuperseded(
            connection_id=sibling["id"],
            superseded_by_id=input_["newConnectionId"],
            bank_name=input_.get("bankName"),
            user_id=input_["userId"],
            company_id=input_["companyId"],
          )
        ),
        session=session,
      )
    except Exception as error:
      log.error("failed to emit bank_connection.superseded", error=str(error), siblingId=sibling["id"])  # noqa: TRY400 - the TS log.error
