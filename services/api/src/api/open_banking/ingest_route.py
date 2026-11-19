"""The bank ingest route (port of src/lib/bank-sync/ingest-route.ts resolveBankIngestRoute, with the
resolve_bank_ingest_route RPC, db_objects: banking, python_service; banking.api.05). The routing-failure helpers of the
same file (isBankRoutingConflict, isBankRouteUnresolved, BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE,
persistBankRouteNeedsConfiguration) live in api.open_banking.bank_sync (banking.api.01) and are re-exported here.

A sync resolves the route before the provider fetch: the connection, its account entry and the cash account bound to
it must still agree, and the route's token names exactly that configuration. The later bank-transaction inserts
(insert_bank_transaction, bind_bank_transaction) resolve it again under FOR SHARE locks (`lock=True`) and refuse a
token that no longer matches, so the token is computed by Postgres (md5 of the jsonb array's text) as the SQL did.
"""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import CashAccountRpcError
from api.common.db_error import db_error
from api.common.shared_types import BankIngestRoute
from api.open_banking.bank_sync import BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE as BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
from api.open_banking.bank_sync import is_bank_route_unresolved as is_bank_route_unresolved
from api.open_banking.bank_sync import is_bank_routing_conflict as is_bank_routing_conflict
from api.open_banking.bank_sync import persist_bank_route_needs_configuration as persist_bank_route_needs_configuration

_WS = r"'\s'"


async def resolve_bank_ingest_route_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  connection_id: UUID | str,
  account_uid: str,
  currency: str,
  lock: bool = False,
) -> dict[str, Any]:
  """resolve_bank_ingest_route(p_company_id, p_connection_id, p_account_uid, p_currency, p_lock): the jsonb route
  `{connectionId, sessionId, accountUid, cashAccountId, ledgerAccount, currency, token}`. Refusals raise PT409 with
  the SQL's names: BANK_INGEST_CONNECTION_CHANGED (no live connection with a session), BANK_INGEST_ACCOUNT_CHANGED (the
  uid is not exactly one enabled entry in that currency), BANK_INGEST_ROUTE_UNRESOLVED (no enabled cash account bound
  to it in that currency on the entry's ledger) and BANK_INGEST_IDENTITY_CHANGED (the entry's IBAN differs from the
  cash account's). `lock` takes the connection and cash account rows FOR SHARE."""
  share = " FOR SHARE" if lock else ""
  params = {"c": str(company_id), "conn": str(connection_id), "uid": account_uid, "cur": currency}
  connection = (
    (
      await session.execute(
        text(
          f"SELECT id, status, superseded_by, session_id FROM public.bank_connections WHERE company_id = CAST(:c AS uuid) AND id = CAST(:conn AS uuid){share}"
        ),
        params,
      )
    )
    .mappings()
    .first()
  )
  if (
    connection is None
    or connection["status"] is None
    or connection["status"] not in ("active", "error")
    or connection["superseded_by"] is not None
    or not connection["session_id"]
  ):
    raise CashAccountRpcError("BANK_INGEST_CONNECTION_CHANGED", "PT409")

  # The entry checks run in SQL: the ::boolean cast and upper() are Postgres's (a bad 'enabled' value raises 22P02
  # there, as it did in the function).
  entries = (
    await session.execute(
      text(
        """SELECT count(*) FROM public.bank_connections bc, jsonb_array_elements(coalesce(bc.accounts_data, '[]'::jsonb)) a
            WHERE bc.id = CAST(:conn AS uuid) AND a->>'uid' = CAST(:uid AS text)"""
      ),
      params,
    )
  ).scalar_one()
  if entries != 1:
    raise CashAccountRpcError("BANK_INGEST_ACCOUNT_CHANGED", "PT409")
  account_changed = (
    await session.execute(
      text(
        """SELECT coalesce((value->>'enabled')::boolean, true) IS NOT TRUE
                  OR upper(value->>'currency') IS DISTINCT FROM upper(CAST(:cur AS text))
             FROM public.bank_connections bc, jsonb_array_elements(bc.accounts_data)
            WHERE bc.id = CAST(:conn AS uuid) AND value->>'uid' = CAST(:uid AS text)"""
      ),
      params,
    )
  ).scalar_one()
  if account_changed:
    raise CashAccountRpcError("BANK_INGEST_ACCOUNT_CHANGED", "PT409")

  cash = (
    (
      await session.execute(
        text(
          f"""WITH entry AS (
                SELECT value AS a FROM public.bank_connections bc, jsonb_array_elements(bc.accounts_data)
                 WHERE bc.id = CAST(:conn AS uuid) AND value->>'uid' = CAST(:uid AS text)
              ), cash AS (
                SELECT * FROM public.cash_accounts
                 WHERE company_id = CAST(:c AS uuid) AND bank_connection_id = CAST(:conn AS uuid)
                   AND external_uid = CAST(:uid AS text) LIMIT 1{share}
              )
              SELECT cash.id, cash.ledger_account, upper(cash.currency) AS currency,
                     cash.id IS NULL OR cash.enabled IS NOT TRUE
                       OR upper(cash.currency) IS DISTINCT FROM upper(CAST(:cur AS text))
                       OR entry.a->>'ledger_account' IS DISTINCT FROM cash.ledger_account AS unresolved,
                     nullif(regexp_replace(entry.a->>'iban', {_WS}, '', 'g'), '') IS NOT NULL
                       AND upper(regexp_replace(entry.a->>'iban', {_WS}, '', 'g'))
                         IS DISTINCT FROM upper(regexp_replace(cash.iban, {_WS}, '', 'g')) AS identity_changed,
                     md5(jsonb_build_array('bank-route-v1', CAST(:c AS uuid), CAST(:conn AS uuid),
                       CAST(:sid AS text), CAST(:uid AS text), cash.id, cash.ledger_account,
                       upper(cash.currency), upper(regexp_replace(cash.iban, {_WS}, '', 'g')),
                       cash.bban, cash.enabled, entry.a->>'enabled')::text) AS token
                FROM entry LEFT JOIN cash ON true"""
        ),
        {**params, "sid": connection["session_id"]},
      )
    )
    .mappings()
    .one()
  )
  if cash["unresolved"]:
    raise CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409")
  if cash["identity_changed"]:
    raise CashAccountRpcError("BANK_INGEST_IDENTITY_CHANGED", "PT409")
  return {
    "connectionId": str(connection["id"]),
    "sessionId": connection["session_id"],
    "accountUid": account_uid,
    "cashAccountId": str(cash["id"]),
    "ledgerAccount": cash["ledger_account"],
    "currency": cash["currency"],
    "token": cash["token"],
  }


async def resolve_bank_ingest_route(
  session: AsyncSession, company_id: UUID | str, connection_id: UUID | str, account_uid: str, currency: str
) -> BankIngestRoute:
  """resolveBankIngestRoute: the checked route, resolved before the provider fetch (the inserts validate the same
  token under locks). A PT409 refusal keeps the raised name as its message (what conflict_code() and
  is_bank_route_unresolved() dispatch on); any other database error is wrapped as 'Bank ingest route: ...' with its
  SQLSTATE. A route that does not describe exactly this connection, account and currency raises."""
  try:
    data = await resolve_bank_ingest_route_rpc(session, company_id, connection_id, account_uid, currency)
  except CashAccountRpcError as e:
    raise db_error({"message": str(e), "code": e.code}, None if e.code == "PT409" else "Bank ingest route") from e
  except DBAPIError as e:
    fields: Any = e
    code = getattr(getattr(e, "orig", None), "sqlstate", None)
    raise db_error(fields, None if code == "PT409" else "Bank ingest route") from e
  route = data
  if (
    not route
    or not route.get("token")
    or not route.get("cashAccountId")
    or not route.get("ledgerAccount")
    or not route.get("sessionId")
    or route.get("accountUid") != account_uid
    or route.get("connectionId") != str(connection_id)
    or route.get("currency") != currency.upper()
  ):
    raise RuntimeError("Bank ingest route could not be resolved")
  return cast(BankIngestRoute, route)
