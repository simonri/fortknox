"""Sync one Enable Banking account's booked transactions (port of src/extensions/general/enable-banking/lib/sync.ts,
banking.api.05).

The route is resolved first (the connection, its account entry and the bound cash account must still agree), then
the booked rows come either directly from Enable Banking (this installation's own credentials) or through the hosted
connector (POST {connector}/sync), and both paths converge on the same external ids, ingest, archive and balance
refresh, so a company moved to the connector produces byte-identical stored keys. Raw provider pages are archived as
räkenskapsinformation (BFL 7 kap), and every row links to the page it came in. An Open Payments connection is read
through Connect's AIS family instead (api.transactions.bank_feed_sync), its failures translated into the errors every
caller here already handles.

`account` is the stored accounts_data entry and is updated in place (dedup_scope, accepted_history_days, balance,
available_balance, balance_updated_at, balance_reference): the caller's accounts_data write-back persists what the sync stamped.
"""

import asyncio
import json
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text as sql_text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.common import fetch as fetch_module
from api.common.abort import AbortController, race_signal
from api.common.dates import bank_booking_day
from api.common.js_error import error_name, error_with, js_slice, js_str
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.js_number import js_parse_int
from api.mcp import service as connect
from api.open_banking import api_client, ingest_route
from api.open_banking.api_client import (
  AspspUnavailableError,
  ConnectorSyncError,
  ProviderCredentialError,
  SessionExpiredError,
  bank_rate_limited,
  is_credential_rejection,
)
from api.open_banking.history_window import history_window_days
from api.open_banking.psu_headers import psu_headers_of
from api.transactions import bank_feed_page_arrival, bank_feed_sync
from api.transactions import service as transactions_service
from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR, aggregator_of
from api.transactions.bank_card_hold import is_nordea_card_hold
from api.transactions.bank_feed_errors import ConsentOverError, ProviderUnavailableError, RateLimitedError
from api.transactions.external_id import FALLBACK_DESCRIPTION, build_stable_external_ids, drop_repeated_bank_rows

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


NOT_BOOKED_STATUSES = frozenset({"PDNG", "HOLD", "SCHD", "CNCL", "RJCT"})
"""Entry statuses that are not booked, whatever date the bank puts on them: Svea dates its pending card purchases (PDNG
with a booking_date, in the purchase's own currency). Any other status, or none, keeps the rule that a booking_date means
booked."""

_TRANSACTION_STATUSES = frozenset({"BOOK", "CNCL", "HOLD", "OTHR", "PDNG", "RJCT", "SCHD"})
_DATE_FIELDS = ("booking_date", "value_date", "transaction_date")


def _status_of(entry: Mapping[str, Any]) -> str:
  status = entry.get("status")
  return js_trim(status).upper() if isinstance(status, str) else ""


def _trimmed_date(value: Any) -> str | None:
  """A date the bank sent, as the Swedish day; a value that is no date passes as sent."""
  if not isinstance(value, str) or js_trim(value) == "":
    return None
  return bank_booking_day(value) or js_trim(value)


def booked_date_of(entry: Mapping[str, Any]) -> str | None:
  """bookedDateOf: the day a fetched entry is booked on, None when it is not booked (and so not imported). A booking_date
  means booked, unless the bank marks the entry as not booked. An entry the bank marks BOOK but sends without a
  booking_date is booked on its value_date, else its transaction_date (PayPal, crm#1767)."""
  status = _status_of(entry)
  if status in NOT_BOOKED_STATUSES:
    return None
  booking_date = _trimmed_date(entry.get("booking_date"))
  if booking_date:
    return booking_date
  if status != "BOOK":
    return None
  return _trimmed_date(entry.get("value_date")) or _trimmed_date(entry.get("transaction_date"))


def not_booked_reasons(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
  """notBookedReasons: why entries were skipped, counted by the bank's status and the dates the entry carried, e.g.
  {'BOOK/value_date': 3}. Codes and field names only, never a value (PH 221)."""
  reasons: dict[str, int] = {}
  for entry in entries:
    raw = _status_of(entry)
    status = "NONE" if raw == "" else raw if raw in _TRANSACTION_STATUSES else "OTHER"
    dates = [field for field in _DATE_FIELDS if isinstance(entry.get(field), str) and js_trim(entry[field]) != ""]
    key = f"{status}/{'+'.join(dates) if dates else 'no_dates'}"
    reasons[key] = reasons.get(key, 0) + 1
  return reasons


def _page_of_each_row(raw_pages: Sequence[str], row_count: int) -> list[int] | None:
  """The raw page each fetched row arrived in: page p holds the next `transactions.length` rows, in order. None when the
  counts do not add up to the fetched rows, so no row links to a wrong page."""
  pages: list[int] = []
  try:
    for index, page in enumerate(raw_pages):
      rows = json.loads(page).get("transactions")
      pages.extend([index] * (len(rows) if isinstance(rows, list) else 0))
  except (ValueError, AttributeError):
    return None
  return pages if len(pages) == row_count else None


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
    # The connector refused this installation's key (or relayed Enable Banking refusing ours): never a dead session.
    if is_credential_rejection(response.status_code, text):
      raise ProviderCredentialError(response.status_code, js_slice(text, 500))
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
  requestedFromDate, effectiveFromDate?, historyNarrowed, transactionIds?, truncated?, notBooked?, otherCurrency?}` (keys
  the TS left undefined are absent). truncated: the read stopped at the page cap (PH 195). notBooked: entries the bank
  sent that are not booked. otherCurrency: booked entries ingest set aside as another currency than the account's.
  `ingest` defaults to api.transactions.service.ingest_transactions, looked up at call time. `sync_options`:
  skipAutoCategorization, rawInsertOnly, strategy ('longest' asks for the deepest history), signer (the person asking,
  {ipAddress, userAgent}; not through the connector) and bankName (Nordea's card holds are not booked)."""
  options = sync_options or {}
  strategy = options.get("strategy")
  bank_route = await ingest_route.resolve_bank_ingest_route(session, company_id, connection_id, account["uid"], account["currency"])
  if account.get("ledger_account") and account["ledger_account"] != bank_route["ledgerAccount"]:
    raise error_with("Bank account configuration changed before sync; reload the connection", code="PT409")
  # The route names the aggregator of the row it just verified.
  if aggregator_of(bank_route) == OPEN_PAYMENTS_AGGREGATOR:
    return await _sync_open_payments_account(
      session, company_id, user_id, connection_id, account, from_date, to_date, dict(bank_route), ingest or transactions_service.ingest_transactions, options
    )
  # The person asking, as PSU headers: absent on the cron and the agent sync.
  psu = psu_headers_of(options.get("signer"))
  bank_name = options.get("bankName")
  log.info(
    "[enable-banking] syncAccountTransactions starting",
    connectionId=connection_id,
    accountUid=account["uid"],
    fromDate=from_date,
    toDate=to_date,
    strategy=strategy,
    personPresent=psu is not None,
  )

  connector = connect.bank_connector_mode(company_id)
  # (fields, booked day, index into raw_pages when known: the direct path rebuilds it, the connector reports it).
  booked_entries: list[tuple[dict[str, Any], str, int | None]]
  skipped_reasons: dict[str, int] | None = None
  effective_from_date: str | None = None
  history_narrowed = False
  truncated = False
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
    truncated = remote.get("truncated") is True
    booked_entries = []
    for tx in remote["transactions"]:
      # The connector's amount is a JSON number. Money is a Decimal with the JS number's digits, as the direct path's
      # convert_transaction gives it, so both paths hand build_stable_external_ids and the ingest the same value.
      fields: dict[str, Any] = {"amount": api_client.js_amount(tx["amount"]), "currency": tx["currency"], "description": tx["description"]}
      for key in (
        "counterparty_name",
        "counterparty_account",
        "reference",
        "value_date",
        "provider_transaction_id",
        "end_to_end_id",
        "counterparty_iban",
        "merchant_category_code",
        "bank_transaction_code",
        "proprietary_bank_transaction_code",
        "counterparty_org_number",
        "instructed_currency",
        "is_enriched",
      ):
        if tx.get(key) is not None:
          fields[key] = tx[key]
      for key in ("instructed_amount", "exchange_rate", "balance_after"):
        if tx.get(key) is not None:
          fields[key] = api_client.js_amount(tx[key])
      booked_entries.append((fields, tx["booking_date"], tx.get("raw_page_index")))
  else:
    fetched = await api_client.get_all_transactions_with_raw(
      account["uid"], from_date, to_date, strategy, {"acceptedHistoryDays": account.get("accepted_history_days"), **({"psu": psu} if psu else {})}
    )
    raw_pages = list(fetched["rawPages"])
    total_fetched = len(fetched["transactions"])
    effective_from_date = fetched.get("effectiveDateFrom")
    history_narrowed = fetched.get("narrowed") is True
    truncated = fetched.get("truncated") is True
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
    row_pages = _page_of_each_row(raw_pages, len(fetched["transactions"]))
    # Only BOOKED transactions are ingested: a pending row is unstable across syncs (its date, hence its dedup id,
    # drifts once it books). The booked day is read from the RAW transaction, index-aligned with bank_transactions:
    # convert_transaction's booking_date already falls back to value_date/today, and a date alone is not enough
    # (booked_date_of).
    skipped_raw: list[Mapping[str, Any]] = []
    booked_entries = []
    for i, tx in enumerate(bank_transactions):
      raw_tx = fetched["transactions"][i]
      booking_date = booked_date_of(raw_tx)
      if booking_date:
        booked_entries.append((tx, booking_date, row_pages[i] if row_pages else None))
      else:
        skipped_raw.append(raw_tx)
    if skipped_raw:
      skipped_reasons = not_booked_reasons(skipped_raw)

  # Nordea's card holds come dated and marked BOOK, on either path: not booked, so they count with the entries skipped.
  dated_entries = len(booked_entries)
  booked_entries = [entry for entry in booked_entries if not is_nordea_card_hold(bank_name, entry[0]["description"])]
  card_holds = dated_entries - len(booked_entries)

  # The date range actually returned, to compare against the requested window.
  min_booking_date: str | None = None
  max_booking_date: str | None = None
  for _, booking_date, _page in booked_entries:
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
    **({"truncated": True} if truncated else {}),
  )
  skipped_pending = total_fetched - len(booked_entries)
  if skipped_pending > 0:
    log.info(
      "[enable-banking] Skipped pending transactions (not booked or no booking_date)",
      connectionId=connection_id,
      accountUid=account["uid"],
      skippedPending=skipped_pending,
      total=total_fetched,
      **({"reasons": skipped_reasons} if skipped_reasons else {}),
      **({"cardHolds": card_holds} if card_holds > 0 else {}),
    )

  # A bank entry this response served more than once is one transaction (crm#1295): dropped before the ids are built.
  unique_entries = drop_repeated_bank_rows(
    booked_entries,
    lambda entry: {
      "providerTransactionId": entry[0].get("provider_transaction_id"),
      "date": entry[1],
      "amount": entry[0]["amount"],
      "description": entry[0]["description"],
    },
  )
  if len(unique_entries) < len(booked_entries):
    log.warning(
      "[enable-banking] Dropped bank rows the response repeated",
      connectionId=connection_id,
      accountUid=account["uid"],
      repeated=len(booked_entries) - len(unique_entries),
      total=len(booked_entries),
    )
    booked_entries = unique_entries

  # A stable, content-based external_id per booked transaction (never the bank's unstable transaction id), scoped by
  # the pinned dedup_scope, else the normalized IBAN, else the provider uid. The scope is stamped back for legacy rows
  # so the caller's accounts_data write-back persists it.
  iban = account.get("iban")
  account_scope = account.get("dedup_scope") or (_strip_ws(iban).upper() if isinstance(iban, str) else None) or account["uid"]
  if not account.get("dedup_scope"):
    account["dedup_scope"] = account_scope
  external_ids = build_stable_external_ids("eb", account_scope, [{"date": d, "amount": tx["amount"]} for tx, d, _page in booked_entries])

  # Archive the raw PSD2 responses as räkenskapsinformation (BFL 7 kap). The id of each archived page is kept, so every row
  # links to the page it came in, and each page is recorded as a bank_feed arrival. An archive failure never fails the
  # sync, but the page's rows land without their evidence for good (a re-sync deduplicates them): an error. Each upload
  # runs in its own savepoint so a refused write does not poison the session.
  archived_page_ids: list[str | None] = []
  for i, page in enumerate(raw_pages):
    archived_page_ids.append(None)
    try:
      stamp = _iso_now().replace(":", "-").replace(".", "-")
      file_name = f"psd2-response_{connection_id}_{account['uid']}_{stamp}_p{i + 1}.json"
      async with session.begin_nested():
        archived = await document_service.upload_document(
          session, user_id, company_id, {"name": file_name, "buffer": page.encode("utf-8"), "type": "application/json"}, {"upload_source": "api"}
        )
      archived_page_ids[i] = str(archived["id"])
    except Exception as archive_error:
      log.exception(
        "raw bank response page not archived",
        error=archive_error,
        connectionId=connection_id,
        companyId=company_id,
        accountUid=account["uid"],
        page=i + 1,
      )
    page_id = archived_page_ids[i]
    if page_id:
      await bank_feed_page_arrival.record_bank_feed_page_arrival(
        session,
        company_id=company_id,
        user_id=user_id,
        document_id=page_id,
        connection_id=connection_id,
        account_uid=account["uid"],
        page=i + 1,
        aggregator="enable_banking",
      )

  # Counterparty identification: prefer IBAN (international, normalized) over BBAN/BG numbers.
  raw_transactions: list[dict[str, Any]] = []
  for i, (tx, booking_date, page_index) in enumerate(booked_entries):
    cp_account = tx.get("counterparty_account")
    looks_like_iban = bool(cp_account) and _LOOKS_LIKE_IBAN.search(_strip_ws(cp_account)) is not None
    mcc = tx.get("merchant_category_code")
    row_currency = (tx.get("currency") or account["currency"]).upper()
    instructed_currency = (tx.get("instructed_currency") or "").upper() or None
    foreign_purchase = tx.get("instructed_amount") is not None and instructed_currency is not None and instructed_currency != row_currency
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
        "value_date": tx.get("value_date") or None,
        "provider_transaction_id": tx.get("provider_transaction_id") or None,
        "end_to_end_id": tx.get("end_to_end_id") or None,
        "raw_document_id": archived_page_ids[page_index] if page_index is not None and 0 <= page_index < len(archived_page_ids) else None,
        "bank_connection_id": connection_id,
        "import_source": "enable_banking",
        "counterparty_iban": _strip_ws(tx.get("counterparty_iban") or "").upper() or (_strip_ws(cp_account) if looks_like_iban else None),
        "counterparty_account": cp_account if not looks_like_iban else None,
        # The enrichment fields: the bank's rate only on a SEK account, where exchange_rate has no Riksbanken meaning.
        "counterparty_org_number": tx.get("counterparty_org_number") or None,
        "instructed_amount": tx["instructed_amount"] if foreign_purchase else None,
        "instructed_currency": instructed_currency if foreign_purchase else None,
        "exchange_rate": tx.get("exchange_rate") if foreign_purchase and row_currency == "SEK" else None,
        "balance_after": tx.get("balance_after"),
        "is_enriched": tx.get("is_enriched"),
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
  # A card hold stored before the holds were left out still holds its index: ingest must not hand it the purchase booked
  # on its day for its amount (crm#2076).
  if bank_name:
    ingest_options["isNotBooked"] = lambda description: is_nordea_card_hold(bank_name, description)

  ingest_fn = ingest if ingest is not None else transactions_service.ingest_transactions
  ingest_result = await ingest_fn(session, company_id, user_id, raw_transactions, ingest_options)
  log.info(
    "[enable-banking] Ingest result",
    connectionId=connection_id,
    accountUid=account["uid"],
    imported=ingest_result.get("imported"),
    duplicates=ingest_result.get("duplicates"),
    errors=ingest_result.get("errors"),
    **({"otherCurrency": ingest_result["other_currency"]} if ingest_result.get("other_currency") else {}),
  )
  other_currency = sum((ingest_result.get("other_currency") or {}).values())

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
      balance = await api_client.get_account_balance(account["uid"], psu, account["currency"])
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
        # Replaced with the balance, never kept: an old day next to a new balance would date it wrong.
        account["balance_reference"] = {"date": balance["referenceDate"], "type": balance["type"]} if balance.get("referenceDate") else None
    except Exception:
      pass  # Keep the previous balance, don't update the timestamp

  result: dict[str, Any] = {
    "imported": ingest_result["imported"],
    "duplicates": ingest_result["duplicates"],
    "errors": ingest_result["errors"],
    "requestedFromDate": from_date,
    "historyNarrowed": history_narrowed,
  }
  if ingest_result.get("transaction_ids") is not None:
    result["transactionIds"] = ingest_result["transaction_ids"]
  if min_booking_date is not None:
    result["returnedMinBookingDate"] = min_booking_date
  if max_booking_date is not None:
    result["returnedMaxBookingDate"] = max_booking_date
  if effective_from_date is not None:
    result["effectiveFromDate"] = effective_from_date
  if truncated:
    result["truncated"] = True
  if skipped_pending > 0:
    result["notBooked"] = skipped_pending
  if other_currency > 0:
    result["otherCurrency"] = other_currency
  return result


async def _sync_open_payments_account(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  account: dict[str, Any],
  from_date: str,
  to_date: str,
  bank_route: dict[str, Any],
  ingest: IngestFn,
  options: Mapping[str, Any],
) -> dict[str, Any]:
  """syncOpenPaymentsAccountAsEnableBanking: the same signature and result through api.transactions.bank_feed_sync, with the
  typed Connect failures translated into the classes this package's callers dispatch on."""
  connection: Mapping[str, Any] = {}
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          sql_text("SELECT affiliated_aspsp_id, psu_type FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": connection_id, "c": company_id},
        )
      ).mappings()
      connection = dict(row.first() or {})
  except DBAPIError:
    connection = {}
  party = await bank_feed_sync.build_bank_feed_party(
    session,
    {
      "companyId": company_id,
      "bic": bank_route.get("bic") or "",
      "affiliatedAspspId": connection.get("affiliated_aspsp_id"),
      "psuType": connection.get("psu_type"),
      "signer": options.get("signer") or bank_feed_sync.UNATTENDED_SIGNER,
      # The PSU-ID the consent was created with, when one is kept.
      "connectionId": connection_id,
    },
  )
  if not party["ok"]:
    raise RuntimeError(f"Open Payments sync: {party['outcome']['code']}")
  try:
    result = await bank_feed_sync.sync_open_payments_account(
      session,
      {
        "companyId": company_id,
        "userId": user_id,
        "connectionId": connection_id,
        "account": account,
        "fromDate": from_date,
        "toDate": to_date,
        "bankRoute": bank_route,
        "party": party["party"],
        "ingest": ingest,
        **({"bankName": options["bankName"]} if options.get("bankName") else {}),
        "options": {key: True for key in ("skipAutoCategorization", "rawInsertOnly") if options.get(key)},
      },
    )
  except Exception as error:
    translated = to_enable_banking_sync_error(error, from_date)
    if translated is error:
      raise
    raise translated from error
  out: dict[str, Any] = {
    "imported": result["imported"],
    "duplicates": result["duplicates"],
    "errors": result["errors"],
    "requestedFromDate": from_date,
    "historyNarrowed": result["historyNarrowed"],
  }
  out.update({k: result[k] for k in ("transactionIds", "returnedMinBookingDate", "returnedMaxBookingDate", "effectiveFromDate") if result.get(k) is not None})
  if result.get("truncated"):
    out["truncated"] = True
  if result.get("otherCurrency"):
    out["otherCurrency"] = result["otherCurrency"]
  return out


def to_enable_banking_sync_error(error: Exception, from_date: str) -> Exception:
  """toEnableBankingSyncError: Connect's typed AIS failures as the errors every Enable Banking sync caller dispatches
  on."""
  if isinstance(error, ConsentOverError):
    return SessionExpiredError(error.status if error.status is not None else 410, error.code)
  if isinstance(error, RateLimitedError):
    rate_limit: dict[str, Any] = {"dailyQuota": True}
    if error.retry_after_seconds:
      rate_limit["retryAfterSeconds"] = error.retry_after_seconds
    return AspspUnavailableError(error.status if error.status is not None else 429, error.code, "rate-limited", from_date, rate_limit)
  if isinstance(error, ProviderUnavailableError):
    return ConnectorSyncError(error.status, error.code, "")
  return error
