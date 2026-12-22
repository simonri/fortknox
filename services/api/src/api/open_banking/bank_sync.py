"""Bank sync outcomes (ports of src/lib/bank-sync/persist-sync-result.ts and the routing-failure half of
src/lib/bank-sync/ingest-route.ts, with the persist_bank_sync_result and persist_bank_sync_failure RPCs (db_objects:
banking, python_service); ported early by banking.api.01 for the sync cron).

A sync records its observations against the configuration and session it started under: a result from a session
the connection no longer holds, or older than one already stored, is refused instead of overwriting newer state.
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.psd2 import as_array, jtext
from api.common.db_error import db_error
from api.common.structured_errors import get_error_entry

_BALANCE_REFERENCE_DATE = re.compile(r"(19|20)[0-9]{2}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])")

_entry = get_error_entry("BANK_INGEST_ROUTE_UNRESOLVED")
assert _entry is not None
BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE: str = _entry.message_sv


def is_bank_routing_conflict(error: object) -> bool:
  """A PT409 refusal from a bank routing guard: the configuration changed under the sync. Retryable."""
  return getattr(error, "code", None) == "PT409"


def is_bank_route_unresolved(error: object) -> bool:
  """The one routing conflict a retry never fixes: the account selection no longer matches the bound cash account."""
  return is_bank_routing_conflict(error) and str(error) == "BANK_INGEST_ROUTE_UNRESOLVED"


class BankBalanceReference(TypedDict):
  """The bank's own day (YYYY-MM-DD) and type for a balance. persist_bank_sync_result_rpc stores it with fetched_at = the
  balance_updated_at it came with; anything but a real day is stored as no reference."""

  date: str
  type: str | None
  fetched_at: NotRequired[str]


class BankSyncResultObsoleteError(Exception):
  def __init__(self, reason: str) -> None:
    super().__init__(f"Bank sync result not persisted: {reason}")


async def _clock_timestamp(session: AsyncSession) -> Any:
  return (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()


def _balance_reference(patch: Mapping[str, Any]) -> tuple[str | None, str | None]:
  """The day and type the bank gave with this balance, `(None, None)` for anything but a real calendar date: it leaves no
  reference and never fails the sync."""
  reference = patch.get("balance_reference")
  if "balance" not in patch or not isinstance(reference, dict):
    return None, None
  day = jtext(reference.get("date"))
  if not day or not _BALANCE_REFERENCE_DATE.fullmatch(day):
    return None, None
  try:
    date.fromisoformat(day)
  except ValueError:
    return None, None
  return day, (jtext(reference.get("type")) or "")[:40] or None


async def persist_bank_sync_result_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  connection_id: UUID | str,
  session_id: str | None,
  started_at: str | None,
  completed_at: str | None,
  accounts: Any,
  initial_sync: Any = None,
) -> dict[str, Any]:
  """The persist_bank_sync_result RPC."""
  c, cid = str(company_id), str(connection_id)
  invalid = (
    await session.execute(
      text("""SELECT CAST(CAST(:s AS text) AS timestamptz) IS NULL OR CAST(CAST(:e AS text) AS timestamptz) IS NULL
                OR CAST(CAST(:s AS text) AS timestamptz) > CAST(CAST(:e AS text) AS timestamptz)
                OR CAST(CAST(:e AS text) AS timestamptz) > clock_timestamp() + interval '5 minutes'"""),
      {"s": started_at, "e": completed_at},
    )
  ).scalar_one()
  if invalid or not isinstance(accounts, list) or (initial_sync is not None and not isinstance(initial_sync, dict)):
    raise CashAccountRpcError("BANK_SYNC_RESULT_INVALID", "22023")
  uids = [jtext(a.get("uid")) if isinstance(a, dict) else None for a in accounts]
  if any(not isinstance(a, dict) or not u for a, u in zip(accounts, uids, strict=True)) or len(uids) != len(set(uids)):
    raise CashAccountRpcError("BANK_SYNC_RESULT_INVALID_ACCOUNTS", "22023")

  exists = (await session.execute(text("SELECT 1 FROM bank_connections WHERE id = :id AND company_id = :c"), {"id": cid, "c": c})).first()
  if exists is None:
    return {"applied": False, "reason": "not_found"}
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  row = (await session.execute(text("SELECT * FROM bank_connections WHERE id = :id AND company_id = :c FOR UPDATE"), {"id": cid, "c": c})).mappings().first()
  if row is None:
    return {"applied": False, "reason": "not_found"}
  if row["session_id"] != session_id:
    return {"applied": False, "reason": "session_changed"}
  if row["status"] is None or row["status"] not in ("active", "error") or row["superseded_by"] is not None:
    return {"applied": False, "reason": "connection_inactive"}
  newer = (
    await session.execute(
      text("SELECT CAST(:prev AS timestamptz) > CAST(CAST(:s AS text) AS timestamptz)"), {"prev": row["sync_result_started_at"], "s": started_at}
    )
  ).scalar_one()
  if newer:
    return {"applied": False, "reason": "newer_result_exists"}
  stored = as_array(row["accounts_data"])
  stored_uids = {jtext(a.get("uid")) for a in stored if isinstance(a, dict)}
  if any(u not in stored_uids for u in uids):
    return {"applied": False, "reason": "accounts_changed"}

  by_uid = {jtext(a.get("uid")): a for a in accounts}
  next_accounts: list[Any] = []
  count = 0
  for account in stored:
    patch = by_uid.get(jtext(account.get("uid"))) if isinstance(account, dict) else None
    if patch is not None:
      count += 1
      account = dict(account)
      scope, patch_scope = jtext(account.get("dedup_scope")) or None, jtext(patch.get("dedup_scope")) or None
      if scope and patch_scope and scope != patch_scope:
        raise CashAccountRpcError("BANK_SYNC_DEDUP_SCOPE_CHANGED", "PT409")
      if not scope and patch_scope:
        account["dedup_scope"] = patch_scope
      if "accepted_history_days" in patch:
        days = int(jtext(patch.get("accepted_history_days")) or 0)
        if days < 0:
          raise CashAccountRpcError("BANK_SYNC_RESULT_INVALID_HISTORY", "22023")
        account["accepted_history_days"] = max(int(jtext(account.get("accepted_history_days")) or 0), days)
      # Whitelist observations: never accept ledger, enabled, IBAN or name.
      observed = (
        (
          await session.execute(
            text("""SELECT CAST(CAST(:at AS text) AS timestamptz) AS at,
                           CAST(CAST(:at AS text) AS timestamptz) IS NOT NULL
                           AND CAST(CAST(:at AS text) AS timestamptz) <= CAST(CAST(:done AS text) AS timestamptz) + interval '5 minutes'
                           AND (nullif(CAST(:prev AS text), '') IS NULL
                             OR CAST(CAST(:at AS text) AS timestamptz) >= CAST(nullif(CAST(:prev AS text), '') AS timestamptz))
                           AS take,
                           to_jsonb(CAST(CAST(:at AS text) AS timestamptz)) AS at_json,
                           to_jsonb(CAST(CAST(:balance AS text) AS numeric)) AS balance_json,
                           to_jsonb(CAST(CAST(:available AS text) AS numeric)) AS available_json"""),
            {
              "at": jtext(patch.get("balance_updated_at")),
              "done": completed_at,
              "prev": jtext(account.get("balance_updated_at")),
              "balance": jtext(patch.get("balance")),
              "available": jtext(patch.get("available_balance")),
            },
          )
        )
        .mappings()
        .one()
      )
      if observed["take"]:
        if "balance" in patch:
          account["balance"] = observed["balance_json"]
        account["available_balance"] = observed["available_json"]
        account["balance_updated_at"] = observed["at_json"]
        reference_date, reference_type = _balance_reference(patch)
        # The same observation sent again without its day (a sync that skipped the refresh) keeps the day it has.
        await session.execute(
          text("""UPDATE cash_accounts
                     SET balance = CASE WHEN :has_balance THEN CAST(CAST(:balance AS text) AS numeric) ELSE balance END,
                         available_balance = CAST(CAST(:available AS text) AS numeric),
                         balance_updated_at = CAST(CAST(:at AS text) AS timestamptz),
                         balance_reference = CASE
                           WHEN NOT :has_reference AND balance_updated_at = CAST(CAST(:at AS text) AS timestamptz) THEN balance_reference
                           WHEN CAST(:reference_date AS text) IS NOT NULL THEN jsonb_build_object('date', CAST(:reference_date AS text),
                             'type', CAST(:reference_type AS text), 'fetched_at', CAST(CAST(:at AS text) AS timestamptz))
                         END
                   WHERE company_id = :c AND bank_connection_id = :b AND external_uid = :u
                     AND (balance_updated_at IS NULL OR balance_updated_at <= CAST(CAST(:at AS text) AS timestamptz))"""),
          {
            "has_balance": "balance" in patch,
            "balance": jtext(patch.get("balance")),
            "available": jtext(patch.get("available_balance")),
            "at": jtext(patch.get("balance_updated_at")),
            "has_reference": "balance_reference" in patch,
            "reference_date": reference_date,
            "reference_type": reference_type,
            "c": c,
            "b": cid,
            "u": jtext(account.get("uid")),
          },
        )
    next_accounts.append(account)

  initial = initial_sync if isinstance(initial_sync, dict) else None
  await session.execute(
    text("""UPDATE bank_connections
               SET accounts_data = CAST(:next AS jsonb),
                   sync_result_started_at = CAST(CAST(:s AS text) AS timestamptz),
                   last_synced_at = greatest(last_synced_at, CAST(CAST(:e AS text) AS timestamptz)),
                   status = 'active', error_message = NULL,
                   initial_sync_completed_at = CASE WHEN :has_initial AND initial_sync_completed_at IS NULL
                     THEN CAST(CAST(:e AS text) AS timestamptz) ELSE initial_sync_completed_at END,
                   initial_sync_requested_from = CASE WHEN :has_initial AND initial_sync_completed_at IS NULL
                     THEN CAST(CAST(:rf AS text) AS date) ELSE initial_sync_requested_from END,
                   initial_sync_returned_min_date = CASE WHEN :has_initial AND initial_sync_completed_at IS NULL
                     THEN CAST(CAST(:rmin AS text) AS date) ELSE initial_sync_returned_min_date END,
                   initial_sync_returned_max_date = CASE WHEN :has_initial AND initial_sync_completed_at IS NULL
                     THEN CAST(CAST(:rmax AS text) AS date) ELSE initial_sync_returned_max_date END,
                   initial_sync_lookback_days = CASE WHEN :has_initial AND initial_sync_completed_at IS NULL
                     THEN CAST(CAST(:lb AS text) AS integer) ELSE initial_sync_lookback_days END
             WHERE id = :id AND company_id = :c"""),
    {
      "next": json.dumps(next_accounts),
      "s": started_at,
      "e": completed_at,
      "has_initial": initial is not None,
      "rf": jtext(initial.get("requested_from")) if initial else None,
      "rmin": jtext(initial.get("returned_min")) if initial else None,
      "rmax": jtext(initial.get("returned_max")) if initial else None,
      "lb": jtext(initial.get("lookback_days")) if initial else None,
      "id": cid,
      "c": c,
    },
  )
  return {"applied": True, "account_count": count}


async def persist_bank_sync_result(session: AsyncSession, input_: Mapping[str, Any]) -> None:
  """Store a completed sync's observations (balances, accepted history, dedup scope) against the configuration and
  session it started under. Raises BankSyncResultObsoleteError when the result was refused. `input_`: {companyId,
  connectionId, sessionId, startedAt, completedAt, accounts, initialSync?}."""
  accounts = []
  for account in input_["accounts"]:
    patch: dict[str, Any] = {"uid": account["uid"]}
    for key in ("balance", "available_balance", "balance_updated_at", "balance_reference", "accepted_history_days", "dedup_scope"):
      if key in account:
        patch[key] = account[key]
    accounts.append(patch)
  initial = input_.get("initialSync")
  try:
    async with session.begin_nested():
      data = await persist_bank_sync_result_rpc(
        session,
        input_["companyId"],
        input_["connectionId"],
        input_.get("sessionId"),
        input_["startedAt"],
        input_["completedAt"],
        json.loads(json.dumps(accounts, default=str)),
        {
          "requested_from": initial["requestedFrom"],
          "returned_min": initial["returnedMin"],
          "returned_max": initial["returnedMax"],
          "lookback_days": initial["lookbackDays"],
        }
        if initial
        else None,
      )
  except CashAccountRpcError as e:
    raise db_error({"message": str(e), "code": e.code}, "Bank sync persistence") from e
  if data.get("applied") is not True:
    raise BankSyncResultObsoleteError(data.get("reason") or "missing_acknowledgement")


async def persist_bank_sync_failure(session: AsyncSession, input_: Mapping[str, Any]) -> bool:
  """The persist_bank_sync_failure RPC: park the connection in 'expired'/'error' with the user message, unless a newer
  result, another session or another state has superseded the failed attempt. `input_`: {companyId, connectionId,
  sessionId, startedAt, status, message}."""
  try:
    async with session.begin_nested():
      invalid = (
        await session.execute(
          text("SELECT CAST(CAST(:s AS text) AS timestamptz) IS NULL OR CAST(CAST(:s AS text) AS timestamptz) > clock_timestamp() + interval '5 minutes'"),
          {"s": input_.get("startedAt")},
        )
      ).scalar_one()
      if invalid or input_.get("status") not in ("expired", "error") or input_.get("message") is None:
        raise db_error({"message": "BANK_SYNC_FAILURE_INVALID", "code": "22023"}, "Bank sync failure persistence")
      rows = (
        await session.execute(
          text("""UPDATE bank_connections
                     SET status = :st, error_message = :m, sync_result_started_at = CAST(CAST(:s AS text) AS timestamptz)
                   WHERE id = :id AND company_id = :c
                     AND session_id IS NOT DISTINCT FROM :sid
                     AND status IN ('active', 'error') AND superseded_by IS NULL
                     AND (sync_result_started_at IS NULL OR sync_result_started_at <= CAST(CAST(:s AS text) AS timestamptz))
                     AND (last_synced_at IS NULL OR last_synced_at <= CAST(CAST(:s AS text) AS timestamptz))
                   RETURNING 1"""),
          {
            "st": input_["status"],
            "m": input_["message"],
            "s": input_["startedAt"],
            "id": str(input_["connectionId"]),
            "c": str(input_["companyId"]),
            "sid": input_.get("sessionId"),
          },
        )
      ).all()
  except DBAPIError as e:
    raise db_error(e, "Bank sync failure persistence") from e
  return len(rows) > 0


async def persist_bank_route_needs_configuration(session: AsyncSession, input_: Mapping[str, Any]) -> None:
  """Store the account-selection advice on a connection whose route the guard cannot resolve (status unchanged)."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""UPDATE bank_connections SET error_message = :m
                 WHERE id = :id AND company_id = :c AND status IN ('active', 'error') AND superseded_by IS NULL"""),
        {"m": BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE, "id": str(input_["connectionId"]), "c": str(input_["companyId"])},
      )
  except DBAPIError as e:
    raise db_error(e, "Bank route failure persistence") from e


__all__: Sequence[str] = [
  "BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE",
  "BankSyncResultObsoleteError",
  "is_bank_route_unresolved",
  "is_bank_routing_conflict",
  "persist_bank_route_needs_configuration",
  "persist_bank_sync_failure",
  "persist_bank_sync_result",
]
