"""The bank ingest route (port of src/lib/bank-sync/ingest-route.ts resolveBankIngestRoute, with the
resolve_bank_ingest_route RPC, db_objects: banking, python_service; banking.api.05). The routing-failure helpers of the
same file (isBankRoutingConflict, isBankRouteUnresolved, BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE,
persistBankRouteNeedsConfiguration) live in api.open_banking.bank_sync (banking.api.01) and are re-exported here.

A sync resolves the route before the provider fetch: the connection, its account entry and the cash account bound to
it must still agree, and the route's token names exactly that configuration. The later bank-transaction inserts
(insert_bank_transaction, bind_bank_transaction) resolve it again under FOR SHARE locks (`lock=True`) and refuse a
token that no longer matches, so the token is computed by Postgres (md5 of the jsonb array's text) as the SQL did.
Those two RPCs (db_objects: banking, python_service) are ported below with the ingest pipeline (banking.api.08).
"""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.manage import CashAccountRpcError
from api.common.db.context import current_db_context
from api.common.db_error import db_error
from api.common.js_json import js_stringify, to_js_value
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
  `{connectionId, sessionId, accountUid, cashAccountId, ledgerAccount, currency, token, aggregator, bic}`. Refusals raise PT409 with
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
          f"""SELECT id, status, superseded_by, session_id, aggregator, bic FROM public.bank_connections
               WHERE company_id = CAST(:c AS uuid) AND id = CAST(:conn AS uuid){share}"""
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
    "aggregator": connection["aggregator"],
    "bic": connection["bic"],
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


def _authenticated_user(session: AsyncSession) -> str | None:
  """The RPCs' `auth.role() = 'authenticated'` caller: a signed-in session (a user actor), as in bulk_book's port.
  Every other door (api key, MCP, agent, cron, system, no context) was the service role there."""
  db_ctx = current_db_context(session)
  if db_ctx is None or db_ctx.user_id is None or db_ctx.actor_type not in (None, "user"):
    return None
  return str(db_ctx.user_id)


_INSERT_BANK_TRANSACTION = """
INSERT INTO public.transactions(
  company_id, user_id, bank_connection_id, cash_account_id, external_id, date,
  description, original_description, transaction_method, bank_transaction_code,
  proprietary_bank_transaction_code, amount, currency, amount_sek, exchange_rate,
  exchange_rate_date, category, is_business, mcc_code, merchant_name, reference,
  import_source, counterparty_iban, counterparty_account, value_date,
  end_to_end_id, provider_transaction_id, raw_document_id,
  counterparty_org_number, instructed_amount, instructed_currency, balance_after,
  is_enriched, enriched_at)
SELECT CAST(:c AS uuid), CAST(:u AS uuid), CAST(:conn AS uuid), CAST(:cash AS uuid),
  v.external_id, v.date, v.description, v.original_description,
  v.transaction_method, v.bank_transaction_code, v.proprietary_bank_transaction_code,
  v.amount, upper(CAST(:cur AS text)), v.amount_sek, v.exchange_rate,
  v.exchange_rate_date, 'uncategorized', NULL, v.mcc_code,
  v.merchant_name, v.reference,
  coalesce((SELECT aggregator FROM public.bank_connections WHERE company_id = CAST(:c AS uuid) AND id = CAST(:conn AS uuid)), 'enable_banking'),
  v.counterparty_iban, v.counterparty_account, v.value_date,
  v.end_to_end_id, v.provider_transaction_id, v.raw_document_id,
  v.counterparty_org_number, v.instructed_amount, upper(v.instructed_currency), v.balance_after,
  v.is_enriched, v.enriched_at
  FROM jsonb_populate_record(NULL::public.transactions, CAST(:p AS jsonb)) v
RETURNING *
"""


async def insert_bank_transaction_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  connection_id: UUID | str,
  account_uid: str,
  currency: str,
  route_token: str | None,
  transaction: Any,
) -> dict[str, Any]:
  """insert_bank_transaction(p_company_id, p_user_id, p_connection_id, p_account_uid, p_currency, p_route_token,
  p_transaction) (db_objects: banking, python_service): resolve the route again under FOR SHARE locks, then refuse a
  token that no longer matches (BANK_INGEST_ROUTE_CHANGED, PT409), an authenticated caller naming another user
  (BANK_INGEST_ACTOR_MISMATCH, 42501), or a payload that is not an object in the route's currency or names a raw document
  of another company (BANK_INGEST_TRANSACTION_INVALID, 22023). Only source fields enter: company, actor, connection, cash
  account, currency (upper-cased), category, is_business and import_source (the connection's aggregator) come from the
  checked context, so a caller cannot inject a journal or invoice anchor. The inserted row (the function's to_jsonb)."""
  route = await resolve_bank_ingest_route_rpc(session, company_id, connection_id, account_uid, currency, lock=True)
  if route_token is None or route_token != route.get("token"):
    raise CashAccountRpcError("BANK_INGEST_ROUTE_CHANGED", "PT409")
  caller = _authenticated_user(session)
  if caller is not None and (user_id is None or str(user_id) != caller):
    raise CashAccountRpcError("BANK_INGEST_ACTOR_MISMATCH", "42501")
  params = {
    "c": str(company_id),
    "u": None if user_id is None else str(user_id),
    "conn": str(connection_id),
    "cur": currency,
    "cash": route["cashAccountId"],
    "p": js_stringify(to_js_value(transaction)),
  }
  invalid = (
    await session.execute(
      text(
        """SELECT jsonb_typeof(CAST(:p AS jsonb)) IS DISTINCT FROM 'object'
             OR upper(CAST(:p AS jsonb)->>'currency') IS DISTINCT FROM upper(CAST(:cur AS text))
             OR (CAST(:p AS jsonb)->>'raw_document_id' IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM public.document_attachments d
               WHERE d.id = CAST(CAST(:p AS jsonb)->>'raw_document_id' AS uuid) AND d.company_id = CAST(:c AS uuid)))"""
      ),
      params,
    )
  ).scalar_one()
  if invalid:
    raise CashAccountRpcError("BANK_INGEST_TRANSACTION_INVALID", "22023")
  return dict((await session.execute(text(_INSERT_BANK_TRANSACTION), params)).mappings().one())


_ANCHORS_CHANGED = """
WITH anchors AS (
  SELECT CAST(:je AS uuid) AS entry_id WHERE CAST(:je AS uuid) IS NOT NULL
  UNION SELECT journal_entry_id FROM public.transaction_voucher_links
    WHERE transaction_id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid) AND role = 'bank_line'
  UNION SELECT journal_entry_id FROM public.invoice_payments
    WHERE transaction_id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid)
  UNION SELECT journal_entry_id FROM public.supplier_invoice_payments
    WHERE transaction_id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid)
)
SELECT EXISTS (
  SELECT 1 FROM anchors a WHERE a.entry_id IS NULL OR NOT EXISTS (
    SELECT 1 FROM public.journal_entries j JOIN public.journal_entry_lines l ON l.journal_entry_id = j.id
     WHERE j.company_id = CAST(:c AS uuid) AND j.id = a.entry_id AND l.account_number = CAST(:ledger AS text)))
"""


async def bind_bank_transaction_rpc(
  session: AsyncSession,
  company_id: UUID | str,
  connection_id: UUID | str,
  account_uid: str,
  currency: str,
  route_token: str | None,
  transaction_id: UUID | str,
  expected_date: Any,
  expected_amount: Any,
) -> str:
  """bind_bank_transaction(p_company_id, p_connection_id, p_account_uid, p_currency, p_route_token, p_transaction_id,
  p_expected_date, p_expected_amount) (db_objects: banking, python_service): adopt the hand-entered row the content
  dedup consumed onto the route's cash account. The route is resolved again under FOR SHARE locks and its token
  checked (BANK_INGEST_ROUTE_CHANGED). The row, locked FOR UPDATE, must still carry the batch's currency, date and
  amount (BANK_INGEST_ADOPTION_CHANGED). A row already bound to the destination, or to a retained twin of the same
  physical account (IBAN + currency), answers that account; bound elsewhere, or turned into a feed row meanwhile,
  refuses. Every accounting anchor (journal_entry_id, bank_line voucher links, invoice and supplier invoice payments)
  must still post to the destination's ledger account (BANK_INGEST_ADOPTION_ANCHOR_CHANGED). The bound cash
  account's id."""
  route = await resolve_bank_ingest_route_rpc(session, company_id, connection_id, account_uid, currency, lock=True)
  if route_token is None or route_token != route.get("token"):
    raise CashAccountRpcError("BANK_INGEST_ROUTE_CHANGED", "PT409")
  params = {
    "c": str(company_id),
    "cash": route["cashAccountId"],
    "tx": str(transaction_id),
    "cur": currency,
    "d": None if expected_date is None else str(expected_date),
    "a": None if expected_amount is None else js_stringify(to_js_value(expected_amount)),
  }
  destination = (
    (
      await session.execute(
        text("SELECT id, ledger_account FROM public.cash_accounts WHERE id = CAST(:cash AS uuid) AND company_id = CAST(:c AS uuid)"), params
      )
    )
    .mappings()
    .first()
  )
  tx = (
    (
      await session.execute(
        text(
          """SELECT id, cash_account_id, bank_connection_id, journal_entry_id,
                    upper(currency) IS DISTINCT FROM upper(CAST(:cur AS text))
                      OR date IS DISTINCT FROM CAST(CAST(:d AS text) AS date)
                      OR amount IS DISTINCT FROM CAST(CAST(:a AS text) AS numeric) AS changed
               FROM public.transactions WHERE id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"""
        ),
        params,
      )
    )
    .mappings()
    .first()
  )
  if tx is None or tx["changed"]:
    raise CashAccountRpcError("BANK_INGEST_ADOPTION_CHANGED", "PT409")
  destination_id = None if destination is None else str(destination["id"])
  if tx["cash_account_id"] is not None:
    if str(tx["cash_account_id"]) == destination_id:
      return destination_id
    # Another writer may have bound the row to a retained twin. The same physical account is still a valid dedup
    # match; never overwrite its anchor.
    twin = (
      await session.execute(
        text(
          f"""SELECT e.id FROM public.cash_accounts e, public.cash_accounts d
               WHERE e.id = CAST(:bound AS uuid) AND e.company_id = CAST(:c AS uuid) AND d.id = CAST(:cash AS uuid)
                 AND nullif(regexp_replace(e.iban, {_WS}, '', 'g'), '') IS NOT NULL
                 AND upper(regexp_replace(e.iban, {_WS}, '', 'g')) = upper(regexp_replace(d.iban, {_WS}, '', 'g'))
                 AND upper(e.currency) = upper(d.currency)"""
        ),
        {**params, "bound": str(tx["cash_account_id"])},
      )
    ).scalar_one_or_none()
    if twin is not None:
      return str(twin)
    raise CashAccountRpcError("BANK_INGEST_ADOPTION_CHANGED", "PT409")
  # The candidate was a manual row. If it became a feed row while this batch was deduplicating, the caller must
  # reconsider the match on a fresh read.
  if tx["bank_connection_id"] is not None:
    raise CashAccountRpcError("BANK_INGEST_ADOPTION_CHANGED", "PT409")
  # Revalidate accounting anchors AFTER locking the transaction: an earlier application-side read cannot prove which
  # ledger an anchor now explains.
  anchors_changed = (
    await session.execute(
      text(_ANCHORS_CHANGED),
      {
        **params,
        "je": None if tx["journal_entry_id"] is None else str(tx["journal_entry_id"]),
        "ledger": None if destination is None else destination["ledger_account"],
      },
    )
  ).scalar_one()
  if anchors_changed:
    raise CashAccountRpcError("BANK_INGEST_ADOPTION_ANCHOR_CHANGED", "PT409")
  updated = (
    await session.execute(
      text(
        """UPDATE public.transactions SET cash_account_id = CAST(:cash AS uuid)
            WHERE id = CAST(:tx AS uuid) AND company_id = CAST(:c AS uuid) AND cash_account_id IS NULL RETURNING id"""
      ),
      params,
    )
  ).first()
  if updated is None:
    raise CashAccountRpcError("BANK_INGEST_ADOPTION_CHANGED", "PT409")
  return str(destination_id)
