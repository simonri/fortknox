"""One Open Payments account's booked transactions into the ledger (port of src/lib/bank-feed/sync.ts), through the same
guarded path as Enable Banking:

- route: the caller resolved resolve_bank_ingest_route (the account must be bound to its cash account) before the bank is
  asked;
- fetch: Connect's syncTransactions pages through the bank's history and answers in the bank sync shape;
- map: 'eb' external ids with the same scope rule as Enable Banking (account_dedup_scope), import_source 'open_payments',
  and what the bank's daily enrichment adds;
- archive: every raw page as räkenskapsinformation (BFL 7 kap), each row linked to the page it arrived in, each page recorded
  as a bank_feed arrival;
- ingest: api.transactions.ingest with the route, so a re-read row that arrives richer updates its stored row;
- balance: refreshed when the stored one is older than BALANCE_MAX_AGE_MS.

api.open_banking.sync delegates here when the route names the Open Payments aggregator; bank_feed_feed calls it directly.
Failures are the adapter's typed errors (bank_feed_errors). Each archived page and arrival is written in a savepoint of its
own, so a refused one never takes the rows with it.
"""

import math
import time
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.cash_accounts.ledger_slots import normalize_iban
from api.common.js_error import error_with, js_str
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.pdf.number_text import js_date_parse_ms
from api.documents.js_number import js_parse_int
from api.transactions import bank_feed_connect, bank_feed_page_arrival
from api.transactions import service as transactions_service
from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.bank_card_hold import is_nordea_card_hold
from api.transactions.bank_feed_account_scope import account_dedup_scope
from api.transactions.bank_feed_errors import ConsentOverError
from api.transactions.external_id import FALLBACK_DESCRIPTION, build_stable_external_ids, drop_repeated_bank_rows
from api.transactions.trigger_sync_contract import iso_ms

archive_log = create_logger("bank-feed/sync")

BALANCE_MAX_AGE_MS = 12 * 60 * 60 * 1000
"""Two balance reads a day at most: the consent's unattended budget is small."""

_WHITESPACE = js_re(r"\s+", "g")
_IBAN_START = js_re(r"^[A-Z]{2}\d")


def _looks_like_iban(value: str | None) -> bool:
  return bool(value) and _IBAN_START.search(_WHITESPACE.sub("", value or "").upper()) is not None


def _ingest_row(tx: Mapping[str, Any], account: Mapping[str, Any], *, external_id: str, connection_id: str, raw_document_id: str | None) -> dict[str, Any]:
  cp_account = tx.get("counterparty_account")
  account_is_iban = _looks_like_iban(cp_account)
  row_currency = (tx.get("currency") or account["currency"]).upper()
  instructed_currency = (tx.get("instructed_currency") or "").upper() or None
  foreign_purchase = tx.get("instructed_amount") is not None and instructed_currency is not None and instructed_currency != row_currency
  mcc = tx.get("merchant_category_code")
  return {
    "date": tx["booking_date"],
    "description": tx.get("description") or tx.get("counterparty_name") or FALLBACK_DESCRIPTION,
    "amount": tx["amount"],
    "currency": row_currency,
    "external_id": external_id,
    "mcc_code": js_parse_int(js_str(mcc)) if mcc else None,
    "merchant_name": tx.get("counterparty_name") or None,
    "reference": tx.get("reference") or None,
    "value_date": tx.get("value_date") or None,
    "end_to_end_id": tx.get("end_to_end_id") or None,
    "provider_transaction_id": tx.get("provider_transaction_id") or None,
    "raw_document_id": raw_document_id,
    "bank_connection_id": connection_id,
    "import_source": OPEN_PAYMENTS_AGGREGATOR,
    "counterparty_iban": normalize_iban(tx.get("counterparty_iban")) or (normalize_iban(cp_account) if account_is_iban else None),
    "counterparty_account": cp_account if cp_account and not account_is_iban else None,
    "bank_transaction_code": tx.get("bank_transaction_code") or None,
    "proprietary_bank_transaction_code": tx.get("proprietary_bank_transaction_code") or None,
    "counterparty_org_number": tx.get("counterparty_org_number") or None,
    "instructed_amount": tx["instructed_amount"] if foreign_purchase else None,
    "instructed_currency": instructed_currency if foreign_purchase else None,
    # The bank's rate only where the row's own amount is already SEK: on a foreign-currency account exchange_rate is the
    # Riksbanken SEK rate ingest fetches, and the bank's rate into that currency must not take its place.
    "exchange_rate": tx.get("exchange_rate") if foreign_purchase and row_currency == "SEK" else None,
    "balance_after": tx.get("balance_after"),
    "is_enriched": tx.get("is_enriched"),
    # The Bankgirot split, when the bank sent one: ingest stores it beside the row (bank_transaction_parts) and suggests the
    # invoice behind each part. An empty array is no split.
    "parts": tx.get("parts") or None,
  }


def map_bank_feed_rows(
  *, rows: Sequence[Mapping[str, Any]], account: Mapping[str, Any], connection_id: str, archived_page_ids: Sequence[str | None]
) -> dict[str, Any]:
  """mapBankFeedRows: the service's rows as ingest rows, `{rows, scope, minBookingDate, maxBookingDate, repeatsDropped,
  rowsWithoutPage}`. External ids come from the same function and the same 'eb' prefix as Enable Banking's, so an account that
  moves between the two aggregators keeps its stored keys and nothing is imported twice. `rowsWithoutPage` counts the rows
  whose raw_page_index names no page of the response (missing, or past the last page): those can never be linked to the
  bank's answer, whatever the archive did."""
  scope = account_dedup_scope(account)
  # A bank entry the response served more than once is one transaction (crm#1295): dropped before the ids are built.
  unique = drop_repeated_bank_rows(
    rows,
    lambda tx: {
      "providerTransactionId": tx.get("provider_transaction_id"),
      "date": tx["booking_date"],
      "amount": tx["amount"],
      "description": tx.get("description"),
    },
  )
  ids = build_stable_external_ids("eb", scope, [{"date": tx["booking_date"], "amount": tx["amount"]} for tx in unique])
  mapped: list[dict[str, Any]] = []
  rows_without_page = 0
  for tx, external_id in zip(unique, ids, strict=True):
    page = tx.get("raw_page_index")
    # A page that failed to archive holds None (the sync logs that); only a row that names no page counts here.
    known_page = page is not None and 0 <= page < len(archived_page_ids)
    if not known_page:
      rows_without_page += 1
    mapped.append(
      _ingest_row(tx, account, external_id=external_id, connection_id=connection_id, raw_document_id=archived_page_ids[page] if known_page else None)
    )
  dates = [tx["booking_date"] for tx in unique]
  return {
    "rows": mapped,
    "scope": scope,
    "minBookingDate": min(dates, default=None),
    "maxBookingDate": max(dates, default=None),
    "repeatsDropped": len(rows) - len(unique),
    "rowsWithoutPage": rows_without_page,
  }


def enrichment_of(enrichment: Mapping[str, Any] | None) -> dict[str, Any] | None:
  """enrichmentOf: the sync response's enrichment in the result's shape; None when the service reported nothing."""
  if not enrichment:
    return None
  return {"lastEnrichedAt": enrichment.get("last_enriched_at"), "windowEnriched": enrichment.get("window_enriched") is True}


async def _archive_pages(session: AsyncSession, input_: Mapping[str, Any], raw_pages: Sequence[str], now: float) -> list[str | None]:
  """The bank's answer is räkenskapsinformation (BFL 7 kap): archived before anything is booked from it. An archive failure
  never fails the sync, but the page's rows land without their evidence for good (a re-sync deduplicates them): an error."""
  company_id, user_id, connection_id = input_["companyId"], input_["userId"], input_["connectionId"]
  account_uid = input_["account"]["uid"]
  stamp = iso_ms(now).replace(":", "-").replace(".", "-")
  archived_page_ids: list[str | None] = []
  for page, raw in enumerate(raw_pages, start=1):
    try:
      async with session.begin_nested():
        archived = await document_service.upload_document(
          session,
          user_id,
          company_id,
          {"name": f"psd2-response_{connection_id}_{account_uid}_{stamp}_p{page}.json", "buffer": raw.encode(), "type": "application/json"},
          {"upload_source": "api"},
        )
    except Exception as archive_error:
      archived_page_ids.append(None)
      archive_log.error(
        "raw bank response page not archived",
        archive_error,
        {"connectionId": connection_id, "companyId": company_id, "accountUid": account_uid, "page": page},
      )
      continue
    document_id = str(archived["id"])
    archived_page_ids.append(document_id)
    await bank_feed_page_arrival.record_bank_feed_page_arrival(
      session,
      company_id=company_id,
      user_id=user_id,
      document_id=document_id,
      connection_id=connection_id,
      account_uid=account_uid,
      page=page,
      aggregator=OPEN_PAYMENTS_AGGREGATOR,
    )
  return archived_page_ids


async def _refresh_balance(connect: Any, input_: Mapping[str, Any], now: float) -> None:
  """The balance only when the stored one has gone stale: every skipped call preserves the consent's scarce unattended
  budget. A consent that is over fails the sync; any other balance failure keeps the previous figure."""
  account = input_["account"]
  updated_at = account.get("balance_updated_at")
  read_at = js_date_parse_ms(updated_at) if updated_at else None
  age_ms = now - read_at if read_at is not None else math.inf
  if 0 <= age_ms < BALANCE_MAX_AGE_MS:
    return
  try:
    balances = await connect.balances(
      input_["companyId"], {"party": input_["party"], "consentId": input_["bankRoute"]["sessionId"], "accountUid": account["uid"]}
    )
  except ConsentOverError:
    raise
  except Exception:
    return
  if balances["booked"] is None:
    return
  account["balance"] = balances["booked"]
  if balances.get("available") is None:
    account.pop("available_balance", None)
  else:
    account["available_balance"] = balances["available"]
  account["balance_updated_at"] = iso_ms(now)


async def sync_open_payments_account(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """syncOpenPaymentsAccount. `input_`: {companyId, userId, connectionId, account, fromDate, toDate, bankRoute, party,
  ingest?, bankName?, options?: {skipAutoCategorization?, rawInsertOnly?}, includeEnrichment?, connect?, now?, onStored?}.

  - `account` is the accounts_data entry, mutated as Enable Banking's is: dedup_scope and the balance fields are stamped for
    the write-back.
  - `bankName` (bank_connections.bank_name): a Nordea card hold is not booked, in the read or stored before.
  - `includeEnrichment` asks the service for the account's enrichment facts (one extra details read at the bank).
  - `onStored(ids)` is told the ids of the rows ingest stored before the checks that can still fail this account: the rows are
    in the inbox either way, and the next read finds them as duplicates and never announces them.

  Answers {imported, duplicates, errors, transactionIds, returnedMinBookingDate, returnedMaxBookingDate, requestedFromDate,
  effectiveFromDate, historyNarrowed, truncated, enrichment, enrichedUpdated, otherCurrency?}."""
  connect = input_.get("connect") or bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    raise RuntimeError("Open Payments is not configured on this installation")
  company_id, connection_id, account = input_["companyId"], input_["connectionId"], input_["account"]
  from_date, bank_route, bank_name = input_["fromDate"], input_["bankRoute"], input_.get("bankName")
  ingest = input_.get("ingest") or transactions_service.ingest_transactions
  now = input_["now"] if input_.get("now") is not None else time.time() * 1000

  remote = await connect.sync_transactions(
    company_id,
    {
      "party": input_["party"],
      "consentId": bank_route["sessionId"],
      "accountUid": account["uid"],
      "accountCurrency": account["currency"].upper(),
      **({"accountUsage": account["usage"]} if account.get("usage") else {}),
      "dateFrom": from_date,
      "dateTo": input_["toDate"],
      **({"include_enrichment": True} if input_.get("includeEnrichment") else {}),
    },
  )
  archived_page_ids = await _archive_pages(session, input_, remote["raw_pages"], now)

  # Connect leaves Nordea's card holds out of the read. One that still comes through is not booked either, so it is left out
  # here too, before the ids are built (crm#2076).
  received = remote["transactions"]
  booked = [tx for tx in received if not is_nordea_card_hold(bank_name, tx.get("description") or "")] if bank_name else received
  if len(booked) < len(received):
    archive_log.info("card holds left out of the read", {"connectionId": connection_id, "accountUid": account["uid"], "cardHolds": len(received) - len(booked)})
  mapped = map_bank_feed_rows(rows=booked, account=account, connection_id=connection_id, archived_page_ids=archived_page_ids)
  if not account.get("dedup_scope"):
    account["dedup_scope"] = mapped["scope"]
  if mapped["rowsWithoutPage"] > 0:
    # The contract keeps raw_page_index optional so an older service still parses: its rows are stored with no link to the
    # bank's answer (BFL 7 kap, #87). Said once per sync so it reaches error tracking the same day.
    archive_log.error(
      "bank rows name no page of the response: stored without a link to the raw bank page",
      {
        "connectionId": connection_id,
        "companyId": company_id,
        "accountUid": account["uid"],
        "rowsWithoutPage": mapped["rowsWithoutPage"],
        "rows": len(mapped["rows"]),
        "pages": len(remote["raw_pages"]),
      },
    )
  if mapped["repeatsDropped"] > 0:
    archive_log.warn(
      "[bank-feed] Dropped bank rows the response repeated",
      {"connectionId": connection_id, "accountUid": account["uid"], "repeated": mapped["repeatsDropped"], "total": len(received)},
    )

  options = input_.get("options") or {}
  ingest_options: dict[str, Any] = {
    "bankRoute": bank_route,
    "settlementAccount": bank_route["ledgerAccount"],
    **{key: True for key in ("skipAutoCategorization", "rawInsertOnly") if options.get(key)},
  }
  # A hold stored before the holds were left out (by either feed) still holds its index: ingest must not hand it the purchase
  # booked on its day for its amount (crm#2076).
  if bank_name:
    ingest_options["isNotBooked"] = lambda description: is_nordea_card_hold(bank_name, description)
  result = await ingest(session, company_id, input_["userId"], mapped["rows"], ingest_options)
  if on_stored := input_.get("onStored"):
    on_stored(result.get("transaction_ids") or [])
  if result["errors"] > 0:
    # Keep the previous cursor so a retry fetches the incomplete batch again; the rows already inserted keep their external
    # ids and dedupe.
    first_error = result.get("first_error") or {}
    detail = first_error["message"] if first_error.get("message") is not None else f"{result['errors']} rows rejected"
    raise error_with(f"Bank transaction persistence failed: {detail}", code=first_error.get("code"))

  await _refresh_balance(connect, input_, now)

  effective_from = remote.get("effective_date_from")
  # Rows in another currency than the account's are set aside by ingest, not a failed batch (crm#1767).
  other_currency = sum((result.get("other_currency") or {}).values())
  return {
    "imported": result["imported"],
    "duplicates": result["duplicates"],
    "errors": result["errors"],
    "transactionIds": result.get("transaction_ids") or [],
    "returnedMinBookingDate": mapped["minBookingDate"],
    "returnedMaxBookingDate": mapped["maxBookingDate"],
    "requestedFromDate": from_date,
    "effectiveFromDate": effective_from,
    "historyNarrowed": bool(effective_from and effective_from > from_date),
    "truncated": remote.get("truncated") is True,
    "enrichment": enrichment_of(remote.get("enrichment")),
    "enrichedUpdated": result.get("enriched_updated") or 0,
    **({"otherCurrency": other_currency} if other_currency > 0 else {}),
  }
