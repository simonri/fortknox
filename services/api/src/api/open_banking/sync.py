"""Sync one Enable Banking account's booked transactions (port of src/extensions/general/enable-banking/lib/sync.ts,
banking.api.05).

The route is resolved first (the connection, its account entry and the bound cash account must still agree), then
the booked rows come either directly from Enable Banking (this installation's own credentials) or through the hosted
connector (POST {connector}/sync), and both paths converge on the same external ids, ingest, archive and balance
refresh, so a company moved to the connector produces byte-identical stored keys. Raw provider pages are archived as
räkenskapsinformation (BFL 7 kap).

`account` is the stored accounts_data entry and is updated in place (dedup_scope, accepted_history_days, balance,
available_balance, balance_updated_at): the caller's accounts_data write-back persists what the sync stamped.
"""

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.common import fetch as fetch_module
from api.common.abort import AbortController, race_signal
from api.common.js_error import error_name, error_with, js_slice, js_str
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.js_number import js_parse_int
from api.mcp import service as connect
from api.open_banking import api_client, ingest_route
from api.open_banking.api_client import ConnectorSyncError, SessionExpiredError, bank_rate_limited
from api.open_banking.history_window import history_window_days
from api.transactions import service as transactions_service
from api.transactions.external_id import FALLBACK_DESCRIPTION, build_stable_external_ids

log = structlog.get_logger("enable-banking")

IngestFn = Callable[[AsyncSession, str, str, list[dict[str, Any]], dict[str, Any] | None], Awaitable[dict[str, Any]]]
"""lib/transactions/ingest ingestTransactions' signature: (session, company_id, user_id, raw, options)."""

BALANCE_MAX_AGE_MS = 12 * 60 * 60 * 1000
"""How long a stored account balance stays fresh before a sync refreshes it. PSD2 unattended consents allow only 4
balance calls per account per day (429 "Consent daily limit 4 is exceeded"); 12h keeps at most 2 balance calls a day
however many manual "Synka nu" clicks or cron runs happen."""

CONNECTOR_SYNC_TIMEOUT_MS = 120_000

_WHITESPACE = js_re(r"\s+", "g")
_LOOKS_LIKE_IBAN = js_re(r"^[A-Z]{2}\d")


def _strip_ws(value: str) -> str:
  return _WHITESPACE.sub("", value)


def _now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


def _iso_now() -> str:
  """new Date().toISOString()."""
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _date_ms(value: str) -> float:
  """`new Date(value).getTime()` for the ISO timestamps the sync writes; NaN for anything it cannot read."""
  try:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except (TypeError, ValueError):
    return math.nan
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=UTC)
  return parsed.timestamp() * 1000


async def fetch_booked_via_connector(connector: Mapping[str, str], args: Mapping[str, Any]) -> dict[str, Any]:
  """fetchBookedViaConnector: booked transactions through the hosted connector. The session id is the
  installation's own; the service proves ownership from its ledger and answers with the contract's response shape. A
  410 (or CONNECTOR_BANK_SESSION_EXPIRED) raises the same SessionExpiredError the direct path raises, the bank's rate
  limit relayed by the service the same rate-limited error, anything else a ConnectorSyncError. The body is read
  inside the timeout window: a service that sends headers and then stalls the body cannot hold the sync open."""
  account = args["account"]
  body: dict[str, Any] = {
    "session_id": args["sessionId"],
    "account_uid": account["uid"],
    "account_currency": account["currency"],
    "date_from": args["fromDate"],
    "date_to": args["toDate"],
  }
  if args.get("strategy"):
    body["strategy"] = args["strategy"]
  controller = AbortController()
  timer = asyncio.get_running_loop().call_later(CONNECTOR_SYNC_TIMEOUT_MS / 1000, controller.abort)
  try:
    try:
      response = await fetch_module.fetch(
        f"{connector['baseUrl']}/sync",
        {
          "method": "POST",
          "signal": controller.signal,
          "redirect": "error",
          "headers": {
            "Authorization": f"Bearer {connector['key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            connect.CONNECTOR_COMPANY_HEADER: args["companyId"],
          },
          "body": json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        },
      )
      raw = await race_signal(response.aread(), controller.signal)
      text = raw.decode("utf-8", errors="replace")
    except Exception as err:
      # Transport failure or the abort above: the connector hop failed, the PSD2 session is untouched. Never a
      # status flip (ConnectorSyncError).
      aborted = error_name(err) == "AbortError"
      raise ConnectorSyncError(None, "CONNECTOR_TIMEOUT" if aborted else "CONNECTOR_TRANSPORT", str(err)) from err
  finally:
    timer.cancel()
  data: Any = None
  try:
    data = json.loads(text) if text else None
  except ValueError:
    data = None
  if not 200 <= response.status_code <= 299:
    envelope = connect.safe_parse_connector_error(data)
    code = envelope["data"]["code"] if envelope.get("success") else f"HTTP_{response.status_code}"
    if response.status_code == 410 or code == "CONNECTOR_BANK_SESSION_EXPIRED":
      raise SessionExpiredError(response.status_code, text)
    # The BANK's rate limit relayed by the service: the same typed error as the direct path, with the bank's
    # Retry-After when the service forwarded it. The service's own budget (CONNECTOR_RATE_LIMITED) stays a connector
    # failure.
    if code == "CONNECTOR_BANK_RATE_LIMITED":
      raise bank_rate_limited(response.status_code, response.headers.get("retry-after"), text, args["fromDate"])
    raise ConnectorSyncError(response.status_code, code, js_slice(text, 500))
  parsed = connect.safe_parse_bank_sync_response(data)
  if not parsed.get("success"):
    # The field paths are the only thing that lets the service side be fixed.
    issues = [f"{'.'.join(str(p) for p in issue.get('path') or []) or '(root)'}: {issue.get('message')}" for issue in parsed.get("issues") or []]
    log.warning(
      "[enable-banking] Connector sync response failed the wire contract",
      connectionId=args["connectionId"],
      accountUid=account["uid"],
      status=response.status_code,
      issues=issues,
    )
    raise ConnectorSyncError(response.status_code, "CONNECTOR_BAD_SHAPE", js_slice(text, 500), issues)
  return parsed["data"]


async def sync_account_transactions(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  account: dict[str, Any],
  from_date: str,
  to_date: str,
  ingest: IngestFn | None = None,
  sync_options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """syncAccountTransactions: `{imported, duplicates, errors, returnedMinBookingDate?, returnedMaxBookingDate?,
  requestedFromDate, effectiveFromDate?, historyNarrowed}` (keys the TS left undefined are absent). `ingest` defaults
  to api.transactions.service.ingest_transactions, looked up at call time. `sync_options`: skipAutoCategorization,
  rawInsertOnly, strategy ('longest' asks for the deepest history)."""
  options = sync_options or {}
  strategy = options.get("strategy")
  bank_route = await ingest_route.resolve_bank_ingest_route(session, company_id, connection_id, account["uid"], account["currency"])
  if account.get("ledger_account") and account["ledger_account"] != bank_route["ledgerAccount"]:
    raise error_with("Bank account configuration changed before sync; reload the connection", code="PT409")
  log.info(
    "[enable-banking] syncAccountTransactions starting",
    connectionId=connection_id,
    accountUid=account["uid"],
    fromDate=from_date,
    toDate=to_date,
    strategy=strategy,
  )

  connector = connect.bank_connector_mode(company_id)
  booked_entries: list[tuple[dict[str, Any], str]]
  effective_from_date: str | None = None
  history_narrowed = False
  if connector:
    remote = await fetch_booked_via_connector(
      connector,
      {
        "sessionId": bank_route["sessionId"],
        "companyId": company_id,
        "connectionId": connection_id,
        "account": account,
        "fromDate": from_date,
        "toDate": to_date,
        "strategy": strategy,
      },
    )
    raw_pages: list[str] = list(remote["raw_pages"])
    total_fetched = len(remote["transactions"]) + remote["skipped_pending"]
    booked_entries = []
    for tx in remote["transactions"]:
      # The connector's amount is a JSON number. Money is a Decimal with the JS number's digits, as the direct path's
      # convert_transaction gives it, so both paths hand build_stable_external_ids and the ingest the same value.
      fields: dict[str, Any] = {"amount": api_client.js_amount(tx["amount"]), "currency": tx["currency"], "description": tx["description"]}
      for key in (
        "counterparty_name",
        "counterparty_account",
        "reference",
        "merchant_category_code",
        "bank_transaction_code",
        "proprietary_bank_transaction_code",
      ):
        if tx.get(key) is not None:
          fields[key] = tx[key]
      booked_entries.append((fields, tx["booking_date"]))
  else:
    fetched = await api_client.get_all_transactions_with_raw(
      account["uid"], from_date, to_date, strategy, {"acceptedHistoryDays": account.get("accepted_history_days")}
    )
    raw_pages = list(fetched["rawPages"])
    total_fetched = len(fetched["transactions"])
    effective_from_date = fetched.get("effectiveDateFrom")
    history_narrowed = fetched.get("narrowed") is True
    # Remember the widest window this bank has ANSWERED for the account, so a later rejection of a window no wider
    # than it reads as the bank being unavailable rather than a too-wide window (#2202). Never shrinks.
    accepted_days = history_window_days(effective_from_date, to_date)
    previous = account.get("accepted_history_days")
    if accepted_days is not None and accepted_days > (previous if previous is not None else -1):
      account["accepted_history_days"] = accepted_days
    if history_narrowed:
      log.warning(
        "[enable-banking] Bank refused the requested history window; synced a narrower one",
        connectionId=connection_id,
        accountUid=account["uid"],
        requestedFromDate=from_date,
        effectiveFromDate=effective_from_date,
        toDate=to_date,
      )
    bank_transactions = [api_client.convert_transaction(tx, account["currency"]) for tx in fetched["transactions"]]
    # Only BOOKED transactions are ingested: a pending row is unstable across syncs (its date, hence its dedup id,
    # drifts once it books). booking_date is read from the RAW transaction, index-aligned with bank_transactions:
    # convert_transaction's booking_date already falls back to value_date/today.
    booked_entries = []
    for i, tx in enumerate(bank_transactions):
      raw_tx = fetched["transactions"][i] if i < len(fetched["transactions"]) else None
      booking_date = raw_tx.get("booking_date") if isinstance(raw_tx, Mapping) else None
      if isinstance(booking_date, str) and js_trim(booking_date) != "":
        booked_entries.append((tx, js_trim(booking_date)))

  # The date range actually returned, to compare against the requested window.
  min_booking_date: str | None = None
  max_booking_date: str | None = None
  for _, booking_date in booked_entries:
    if not min_booking_date or booking_date < min_booking_date:
      min_booking_date = booking_date
    if not max_booking_date or booking_date > max_booking_date:
      max_booking_date = booking_date

  log.info(
    "[enable-banking] Fetched transactions",
    connectionId=connection_id,
    accountUid=account["uid"],
    via="connector" if connector else "direct",
    transactionCount=total_fetched,
    rawPageCount=len(raw_pages),
    requestedFromDate=from_date,
    effectiveFromDate=effective_from_date,
    requestedToDate=to_date,
    returnedMinBookingDate=min_booking_date,
    returnedMaxBookingDate=max_booking_date,
    strategy=strategy,
  )
  skipped_pending = total_fetched - len(booked_entries)
  if skipped_pending > 0:
    log.info(
      "[enable-banking] Skipped pending transactions (no booking_date)",
      connectionId=connection_id,
      accountUid=account["uid"],
      skippedPending=skipped_pending,
      total=total_fetched,
    )

  # A stable, content-based external_id per booked transaction (never the bank's unstable transaction id), scoped by
  # the pinned dedup_scope, else the normalized IBAN, else the provider uid. The scope is stamped back for legacy rows
  # so the caller's accounts_data write-back persists it.
  iban = account.get("iban")
  account_scope = account.get("dedup_scope") or (_strip_ws(iban).upper() if isinstance(iban, str) else None) or account["uid"]
  if not account.get("dedup_scope"):
    account["dedup_scope"] = account_scope
  external_ids = build_stable_external_ids("eb", account_scope, [{"date": d, "amount": tx["amount"]} for tx, d in booked_entries])

  # Counterparty identification: prefer IBAN (international, normalized) over BBAN/BG numbers.
  raw_transactions: list[dict[str, Any]] = []
  for i, (tx, booking_date) in enumerate(booked_entries):
    cp_account = tx.get("counterparty_account")
    looks_like_iban = bool(cp_account) and _LOOKS_LIKE_IBAN.search(_strip_ws(cp_account)) is not None
    mcc = tx.get("merchant_category_code")
    raw_transactions.append(
      {
        "date": booking_date,
        "description": tx.get("description") or tx.get("counterparty_name") or FALLBACK_DESCRIPTION,
        "amount": tx["amount"],
        "currency": tx.get("currency") or account["currency"],
        "external_id": external_ids[i],
        # parseInt(x, 10) reads String(x): a bank may send the MCC as a JSON number.
        "mcc_code": js_parse_int(js_str(mcc)) if mcc else None,
        "merchant_name": tx.get("counterparty_name") or None,
        "reference": tx.get("reference") or None,
        "bank_connection_id": connection_id,
        "import_source": "enable_banking",
        "counterparty_iban": _strip_ws(cp_account) if looks_like_iban else None,
        "counterparty_account": cp_account if not looks_like_iban else None,
        # Verbatim transaction-type codes: the ingest boundary classifies them into transaction_method.
        "bank_transaction_code": tx.get("bank_transaction_code") or None,
        "proprietary_bank_transaction_code": tx.get("proprietary_bank_transaction_code") or None,
      }
    )

  ingest_options: dict[str, Any] = {"bankRoute": bank_route, "settlementAccount": bank_route["ledgerAccount"]}
  if options.get("skipAutoCategorization"):
    ingest_options["skipAutoCategorization"] = True
  if options.get("rawInsertOnly"):
    ingest_options["rawInsertOnly"] = True

  # Archive the raw PSD2 responses as räkenskapsinformation (BFL 7 kap). An archive failure never fails the sync;
  # each upload runs in its own savepoint so a refused write does not poison the session.
  for i, page in enumerate(raw_pages):
    try:
      stamp = _iso_now().replace(":", "-").replace(".", "-")
      file_name = f"psd2-response_{connection_id}_{account['uid']}_{stamp}_p{i + 1}.json"
      async with session.begin_nested():
        await document_service.upload_document(
          session, user_id, company_id, {"name": file_name, "buffer": page.encode("utf-8"), "type": "application/json"}, {"upload_source": "api"}
        )
    except Exception as archive_error:
      log.exception(f"[enable-banking] Failed to archive raw response page {i + 1}:", error=archive_error)

  ingest_fn = ingest if ingest is not None else transactions_service.ingest_transactions
  ingest_result = await ingest_fn(session, company_id, user_id, raw_transactions, ingest_options)
  log.info(
    "[enable-banking] Ingest result",
    connectionId=connection_id,
    accountUid=account["uid"],
    imported=ingest_result.get("imported"),
    duplicates=ingest_result.get("duplicates"),
    errors=ingest_result.get("errors"),
  )

  if ingest_result["errors"] > 0:
    # Keep the previous cursor so a retry fetches the incomplete batch again; inserted rows already have dedup keys.
    first_error = ingest_result.get("first_error")
    first_message = first_error.get("message") if isinstance(first_error, Mapping) else None
    detail = first_message if first_message is not None else f"{ingest_result['errors']} rows rejected"
    raise error_with(
      f"Bank transaction persistence failed: {detail}",
      code=first_error.get("code") if isinstance(first_error, Mapping) else None,
    )

  # Refresh the balance only when the stored one is stale: every skipped call preserves the account's scarce daily
  # BALANCES quota. A missing, unreadable or FUTURE timestamp (negative age) counts as stale.
  updated_at = account.get("balance_updated_at")
  balance_age_ms = _now_ms() - _date_ms(updated_at) if updated_at else math.inf
  balance_is_fresh = not math.isnan(balance_age_ms) and 0 <= balance_age_ms < BALANCE_MAX_AGE_MS
  if balance_is_fresh:
    log.info(
      "[enable-banking] Skipping balance refresh (stored balance is fresh)",
      connectionId=connection_id,
      accountUid=account["uid"],
      balanceUpdatedAt=updated_at,
    )
  else:
    try:
      balance = await api_client.get_account_balance(account["uid"])
      # None: the ASPSP returned no balances at all. Keep the previous value and timestamp rather than a fabricated 0.
      if balance:
        account["balance"] = balance["amount"]
        # Overwrite (not keep) on None: a stale available figure next to a fresh booked one would misstate what can
        # be spent.
        if balance.get("available") is None:
          account.pop("available_balance", None)
        else:
          account["available_balance"] = balance["available"]
        account["balance_updated_at"] = _iso_now()
    except Exception:
      pass  # Keep the previous balance, don't update the timestamp

  result: dict[str, Any] = {
    "imported": ingest_result["imported"],
    "duplicates": ingest_result["duplicates"],
    "errors": ingest_result["errors"],
    "requestedFromDate": from_date,
    "historyNarrowed": history_narrowed,
  }
  if min_booking_date is not None:
    result["returnedMinBookingDate"] = min_booking_date
  if max_booking_date is not None:
    result["returnedMaxBookingDate"] = max_booking_date
  if effective_from_date is not None:
    result["effectiveFromDate"] = effective_from_date
  return result
