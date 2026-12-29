"""The generic transaction ingestion pipeline (port of src/lib/transactions/ingest.ts; the stored-row content-dedup maps
`build_existing_transaction_maps` and `consume_by_external_id` were ported early by banking.api.07 for the read-only
bank-import duplicate preview, api.transactions.dedup_preview, ingest_transactions and the rest by banking.api.08).

ingest_transactions handles, for bank file import and Enable Banking PSD2 sync alike:
1. dedup via external_id (Layer 1, with the stable ids re-keyed against the stored rows first);
1b/1c. content dedup (date + öre + bridging description, the cross-channel mirror and the booked-hand-entered mirror)
   against booked rows of any source and unbooked import-feed rows (Layer 2), with the account and currency guards;
2. the insert (or the checked insert_bank_transaction boundary for a bank route), with the SEK conversion;
3. the Bankgirot split a row carries, then the suggestion passes: the ingest matchers of api.common.composition.ingest_matchers
   (customer invoice, payment order, supplier invoice, ROT/RUT payout), behind the package gate;
4. mapping-rule auto-categorization, development and testing only.
Whether a row is already stored is one decision (decide_ingest_row), shared with the read-only previews of
api.transactions.dedup_preview; every skipped row is named in the result (`skipped`, `duplicates_by_reason`). An Open
Payments row already stored that arrives richer updates the stored row's enrichable fields (enrichment_patch), counted in
`enriched_updated`, and a still-open one whose matching keys changed gets the matchers that take a re-read. At the f55bc8614 pin
(banking.delta.18).

Collaborators are called through their modules (mapping_engine.evaluate_mapping_rules, riksbanken.fetch_exchange_rate, ...),
looked up at call time, so the tests' seams resolve to whatever the module holds then.
"""

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, NotRequired, TypedDict, cast
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import counterparty_templates, mapping_engine, transaction_entries
from api.bookkeeping import service as bookkeeping_service
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.common.composition.deposit_split_booking import DEPOSIT_SPLIT_BOOKING
from api.common.composition.ingest_feeds import INGEST_FEEDS
from api.common.composition.ingest_matchers import INGEST_MATCHERS
from api.common.composition.open_invoices import OPEN_INVOICES
from api.common.dates import add_days_iso
from api.common.db_error import DatabaseError, db_error
from api.common.js_error import database_error_fields, error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.port_stub import PortStub
from api.common.shared_types import IngestOptions, IngestResult, IngestSkippedRow, IngestSkipReason, RawTransaction
from api.common.zod import js_trim
from api.companies import entity_type as entity_type_module
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.invoices import service as invoices_service
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.money import from_double, to_double
from api.settings import Environment, settings
from api.transactions import parts_apply, transaction_method
from api.transactions.external_id import (
  BANK_REDATE_MAX_DAYS,
  amount_to_ore,
  content_bucket_key,
  descriptions_bridge,
  normalize_imported_description,
  reconcile_stable_external_ids,
)
from api.transactions.ingest_feed import feed_carries_splits, feed_rereads_stored_rows
from api.transactions.ingest_matcher import INGEST_POOL_OWNERS, IngestBatch, IngestClaims, IngestMatcherRun, IngestPools, IngestRow, PassOutcome
from api.transactions.ingest_package_gate import RUN_EVERY_MATCHER, gate_ingest_matchers, ingest_package_gating_enabled, read_ingest_package_gate
from api.transactions.origin import is_imported_transaction


class BucketEntry(TypedDict):
  """One existing row in a content-dedup bucket: its normalized, lowercased description, the cash account it settled
  on (None for legacy rows that predate the cash_account_id backfill), the import channel it came from, whether that
  channel is an external feed, its currency (guards every content-dedup match) and its external_id."""

  id: str | None
  desc: str
  cashAccountId: str | None
  source: str | None
  isImportFeed: bool
  currency: str | None
  externalId: str | None
  # With `source` the row's feed: a provider's ids are often minted per connection.
  bankConnectionId: str | None
  # The bank's own id for the row, when the feed sent one.
  providerTransactionId: str | None
  # The batch's feed reads the stored row as not booked (IngestOptions.isNotBooked): id re-keying never gives it an incoming
  # row, and it is no cross-channel mirror twin. Absent for every other row.
  notBooked: NotRequired[bool]


type DescBucket = dict[str, list[BucketEntry]]
"""Content-dedup bucket: a `{date}|{öre}` key mapped to the multiset of existing rows in that bucket, consumed with
COUNTING semantics (one entry is spliced out per deduped incoming row)."""


@dataclass
class ExistingTransactionMaps:
  """booked: booked transactions (any source). unbooked_imported: unbooked rows from any external import feed
  (hand-entered manual/mcp/null rows are excluded: an unbooked hand-entered row is a staged intent, not ledger
  evidence). bucket_key_by_external_id: the content bucket each stored external_id sits in, so a Layer-1 id match
  consumes its stored row even when the incoming row's date or amount drifted into another bucket."""

  booked: DescBucket = field(default_factory=dict)
  unbooked_imported: DescBucket = field(default_factory=dict)
  bucket_key_by_external_id: dict[str, str] = field(default_factory=dict)


def _text(value: Any) -> str | None:
  if value is None:
    return None
  if isinstance(value, UUID):
    return str(value)
  return value


def _add_to_bucket(
  bucket: DescBucket,
  id_: str | None,
  tx_date: str,
  amount: Any,
  description: str,
  cash_account_id: str | None,
  source: str | None,
  is_import_feed: bool,
  currency: str | None,
  external_id: str | None,
  bank_connection_id: str | None,
  provider_transaction_id: str | None,
  not_booked: bool,
) -> str:
  """addToBucket: push a row into its (date, öre) bucket; the description is lowercased and trimmed."""
  key = content_bucket_key(tx_date, amount)
  entry: BucketEntry = {
    "id": id_,
    "desc": js_trim(description.lower()),
    "cashAccountId": cash_account_id,
    "source": source,
    "isImportFeed": is_import_feed,
    "currency": currency,
    "externalId": external_id,
    "bankConnectionId": bank_connection_id,
    "providerTransactionId": provider_transaction_id,
  }
  if not_booked:
    entry["notBooked"] = True
  bucket.setdefault(key, []).append(entry)
  return key


def consume_by_external_id(maps: ExistingTransactionMaps, external_id: str) -> None:
  """consumeByExternalId: remove the stored entry carrying `external_id` from its content bucket once a Layer-1 id
  match has claimed it (booked map first)."""
  bucket_key = maps.bucket_key_by_external_id.get(external_id)
  if bucket_key is None:
    return
  for bucket in (maps.booked, maps.unbooked_imported):
    entries = bucket.get(bucket_key)
    if entries is None:
      continue
    for idx, entry in enumerate(entries):
      if entry["externalId"] == external_id:
        entries.pop(idx)
        return


_STORED_COLUMNS = (
  "id, date, amount, original_description, description, cash_account_id, import_source, bank_connection_id, currency, external_id, provider_transaction_id"
)


async def _stored_rows(session: AsyncSession, where: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  """One map query; None when the database refuses it (the TS caught the throw and skipped that map). No pagination:
  fetchAllRows paged past PostgREST's 1000-row cap, which a direct query does not have."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            f"""SELECT {_STORED_COLUMNS} FROM transactions
                WHERE company_id = :c AND {where} AND date >= CAST(CAST(:f AS text) AS date) AND date <= CAST(CAST(:t AS text) AS date)
                ORDER BY id"""
          ),
          params,
        )
      ).mappings()
      return [dict(r) for r in rows]
  except DBAPIError:
    return None


def _fill(bucket: DescBucket, by_external_id: dict[str, str], rows: list[dict[str, Any]], is_not_booked: Callable[[str], bool] | None) -> None:
  for tx in rows:
    # Key off the immutable bank original, not the user-editable description: a title edit must never make the dedup
    # bridge miss a genuine re-import.
    original = tx["original_description"] if tx["original_description"] is not None else tx["description"]
    original_text = normalize_imported_description(original)
    tx_date = tx["date"].isoformat() if isinstance(tx["date"], date) else tx["date"]
    key = _add_to_bucket(
      bucket,
      _text(tx["id"]),
      tx_date,
      tx["amount"],
      original_text,
      _text(tx["cash_account_id"]),
      tx["import_source"],
      is_imported_transaction({"import_source": tx["import_source"], "bank_connection_id": tx["bank_connection_id"]}),
      tx["currency"],
      tx["external_id"],
      _text(tx["bank_connection_id"]),
      js_trim(tx["provider_transaction_id"] or "") or None,
      is_not_booked is not None and is_not_booked(original_text) is True,
    )
    if tx["external_id"]:
      by_external_id[tx["external_id"]] = key


def _dates_in_order(rows: Sequence[Mapping[str, Any]]) -> list[str | None]:
  """`rows.map((t) => t.date).sort()`: a row without a date sorts last, as undefined does."""
  return sorted((row["date"] for row in rows), key=lambda day: (day is None, day or ""))


def _widen(day: str | None, days: int) -> str | None:
  """A date that is no real date stays as sent, so the read filters on it as before the window was widened."""
  if day is None:
    return None
  try:
    return add_days_iso(day, days)
  except ValueError:
    return day


async def build_existing_transaction_maps(
  session: AsyncSession,
  company_id: UUID | str,
  raw_transactions: Sequence[Mapping[str, Any]],
  is_not_booked: Callable[[str], bool] | None = None,
) -> ExistingTransactionMaps:
  """buildExistingTransactionMaps: the (date, öre)-bucketed maps of the company's already-stored transactions in the
  batch's date range, the stored-row universe every content-dedup layer works against. The range reaches
  BANK_REDATE_MAX_DAYS beyond the batch on both sides, so the stored row of an entry the bank has since re-dated is there
  for the bank-id pairing; no other layer reads those extra days. A refused map query leaves that map empty
  (non-critical: that dedup layer is skipped). `is_not_booked` (IngestOptions.isNotBooked) marks the stored
  rows the batch's feed reads as not booked, by their bank text."""
  maps = ExistingTransactionMaps()
  if not raw_transactions:
    return maps
  dates = _dates_in_order(raw_transactions)
  params = {"c": company_id, "f": _widen(dates[0], -BANK_REDATE_MAX_DAYS), "t": _widen(dates[-1], BANK_REDATE_MAX_DAYS)}

  booked = await _stored_rows(session, "journal_entry_id IS NOT NULL", params)
  if booked is not None:
    _fill(maps.booked, maps.bucket_key_by_external_id, booked, is_not_booked)

  # ALL unbooked import-feed rows, not just enable_banking: feeds always set a non-null import_source outside the
  # user-created allowlist (manual/mcp); null / manual / mcp are hand-entered and intentionally excluded.
  unbooked = await _stored_rows(
    session, "journal_entry_id IS NULL AND import_source IS NOT NULL AND import_source <> 'manual' AND import_source <> 'mcp'", params
  )
  if unbooked is not None:
    _fill(maps.unbooked_imported, maps.bucket_key_by_external_id, unbooked, is_not_booked)
  return maps


# Sentinel for a (date, öre) bucket whose incoming rows carry more than one currency: the booked-hand-entered mirror's
# per-bucket currency gate cannot be evaluated there, so the mirror is disabled for that bucket.
_MIXED_CURRENCIES: Any = object()

_RATE_FETCH_CONCURRENCY = 4

log = structlog.get_logger("transactions.ingest")


class _Refusal(TypedDict):
  message: str
  code: str | None
  details: str | None
  hint: str | None


def _js_len(value: str) -> int:
  """JS `.length`: UTF-16 code units."""
  return len(value.encode("utf-16-le")) // 2


def _or_null(value: Any) -> Any:
  """`value || null`: every JS-falsy value (None, '', 0, NaN, False) becomes None."""
  if (
    value is None
    or value is False
    or value == ""
    or (isinstance(value, int | float | Decimal) and not isinstance(value, bool) and (value == 0 or value != value))
  ):
    return None
  return value


def _amount(value: Any) -> Decimal | None:
  """The amount as Postgres receives it over PostgREST: a JS number's shortest digits. A row without one is refused there."""
  if value is None or isinstance(value, Decimal):
    return value
  if isinstance(value, float):
    return from_double(value)
  return Decimal(value)


def _is_positive(value: Any) -> bool:
  return value is not None and _amount(value) > 0


def _is_negative(value: Any) -> bool:
  return value is not None and _amount(value) < 0


def _is_undecided(tx: Mapping[str, Any]) -> bool:
  """Whether a person has not yet decided the stored row: unbooked, unlinked and not ignored."""
  return not (tx.get("journal_entry_id") or tx.get("invoice_id") or tx.get("supplier_invoice_id") or tx.get("is_ignored"))


def _row(row: Mapping[str, Any]) -> dict[str, Any]:
  """A stored transactions row as the pipeline hands it on: ids as strings, dates as 'YYYY-MM-DD'."""
  out: dict[str, Any] = {}
  for key, value in row.items():
    if isinstance(value, UUID):
      out[key] = str(value)
    elif isinstance(value, date):
      out[key] = value.isoformat()
    else:
      out[key] = value
  return out


def _refusal(error: BaseException) -> _Refusal:
  """The supabase-js `{message, code, details, hint}` of a refused insert or RPC."""
  if isinstance(error, CashAccountRpcError):
    return {"message": str(error), "code": error.code, "details": error.detail, "hint": None}
  fields = database_error_fields(error)
  if fields is not None:
    return {"message": fields["message"], "code": fields["code"], "details": fields["details"], "hint": fields["hint"]}
  return {"message": error_message(error), "code": None, "details": None, "hint": None}


def _is_external_id_conflict(error: _Refusal | None) -> bool:
  """The unique index on (company_id, external_id) refusing an insert: the id was stored after the Layer-1 pre-fetch
  read the batch's ids. Matched by index name, so no other constraint is ever read as a duplicate."""
  return error is not None and error["code"] == "23505" and "idx_transactions_company_external_id" in (error["message"] or "")


def _auto_book_enabled() -> bool:
  """`NODE_ENV === 'development' || NODE_ENV === 'test'`: auto-booking never runs on the deployed app."""
  return settings.ENV in (Environment.development, Environment.testing)


async def _unpaid_supplier_invoices(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """`supplier_invoices` `*, supplier:suppliers(*)`, in a matchable status with remaining_amount > 0; [] when the
  read is refused (non-critical: supplier-invoice matching is skipped)."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            """SELECT si.*, to_jsonb(s) AS supplier FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
                WHERE si.company_id = :c AND si.status = ANY(CAST(:statuses AS text[])) AND si.remaining_amount > 0
                ORDER BY si.id"""
          ),
          {"c": company_id, "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES)},
        )
      ).mappings()
      return [_row(r) for r in rows]
  except DBAPIError:
    return []


async def _exchange_rates_by_date(session: AsyncSession, raw_transactions: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
  """`${currency}|${date}` -> the Riksbanken rate valid on that transaction date, one fetch per unique non-SEK pair.
  The TS fired at most four at a time (Promise.allSettled); one session runs them one after another, in the same
  order. A failed or empty fetch leaves the key unset: the row is inserted without amount_sek and stays repairable
  (refresh-exchange-rate). Rates are never made up."""
  rates: dict[str, dict[str, Any]] = {}
  unique_pairs: dict[str, tuple[str, str]] = {}
  for t in raw_transactions:
    currency = t.get("currency")
    tx_date = t.get("date")
    if currency and currency != "SEK" and tx_date:
      key = f"{currency}|{tx_date}"
      if key not in unique_pairs:
        unique_pairs[key] = (currency, tx_date)
  for key, (currency, tx_date) in unique_pairs.items():
    try:
      async with session.begin_nested():
        rate = await riksbanken.fetch_exchange_rate(cast(Any, currency), tx_date, session)
    except PortStub:
      raise
    except Exception:
      continue
    if rate:
      rates[key] = cast(dict[str, Any], rate)
  return rates


async def _cash_account_rows(session: AsyncSession, company_id: UUID | str) -> tuple[list[dict[str, Any]], BaseException | None]:
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT id, ledger_account, iban, currency, enabled, bank_connection_id, invoice_payee FROM cash_accounts WHERE company_id = :c"),
          {"c": company_id},
        )
      ).mappings()
      return [_row(r) for r in rows], None
  except DBAPIError as e:
    return [], e


async def _insert_transaction(session: AsyncSession, payload: Mapping[str, Any]) -> dict[str, Any]:
  """`supabase.from('transactions').insert(payload).select().single()`: the JSON body read into the row type, as
  PostgREST does (json_populate_record), so every column takes Postgres's own cast of the JSON value."""
  cols = ", ".join(_insert_columns(payload))
  picks = ", ".join(f"v.{k}" for k in payload)
  row = (
    (
      await session.execute(
        text(f"INSERT INTO transactions ({cols}) SELECT {picks} FROM jsonb_populate_record(NULL::public.transactions, CAST(:p AS jsonb)) v RETURNING *"),
        {"p": js_stringify(to_js_value(dict(payload)))},
      )
    )
    .mappings()
    .one()
  )
  return _row(row)


@dataclass
class BatchCashAccount:
  """The cash account a batch settles on, plus every row's physical key (IBAN + currency; rows without one omitted)."""

  cash_account_id: str | None = None
  bound_row: dict[str, Any] | None = None
  physical_key_by_id: dict[str, str] = field(default_factory=dict)
  error: BaseException | None = None


async def read_batch_cash_account(session: AsyncSession, company_id: UUID | str, settlement_account: str | None) -> BatchCashAccount:
  """readBatchCashAccount: READ-ONLY; the commit re-enables a disabled account afterwards, a preview never does. A miss
  leaves the rows unbound. Without a settlement account the account guard never rejects, so the read is skipped."""
  account = BatchCashAccount()
  if not settlement_account:
    return account
  rows, account.error = await _cash_account_rows(session, company_id)
  for row in rows:
    # cash_accounts.ledger_account is unique per company.
    if row["ledger_account"] == settlement_account:
      account.cash_account_id = row["id"]
      account.bound_row = row
    key = cash_accounts_service.physical_account_key(row)
    if key:
      account.physical_key_by_id[row["id"]] = key
  return account


async def _rows_by_external_id(session: AsyncSession, company_id: UUID | str, columns: str, external_ids: Sequence[str], context: str) -> list[dict[str, Any]]:
  ids = [e for e in external_ids if e is not None]
  if not ids:
    return []
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text(f"SELECT {columns} FROM transactions WHERE company_id = :c AND external_id = ANY(CAST(:ids AS text[]))"), {"c": company_id, "ids": ids}
      )
      return [_row(r) for r in rows.mappings()]
  except DBAPIError as e:
    raise db_error(e, context) from e


async def fetch_stored_external_ids(session: AsyncSession, company_id: UUID | str, external_ids: Sequence[str]) -> dict[str, str | None]:
  """fetchStoredExternalIds: which of these external_ids are already stored for the company (Layer 1), mapped to the
  stored row's id. Raises when they cannot be read, before any row is decided: a genuinely new row could otherwise be
  taken for a stored twin Layer 1 should have reserved, and never be imported. The TS read in slices sized for the gateway's
  URL limit, which a bound array does not have."""
  rows = await _rows_by_external_id(session, company_id, "id, external_id", external_ids, "Stored external_id read failed")
  return {r["external_id"]: r["id"] for r in rows}


async def fetch_stored_enrichment_rows(session: AsyncSession, company_id: UUID | str, external_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
  """fetchStoredEnrichmentRows: the stored rows the batch's external ids name, whole, for the update on re-read. Raises
  like fetch_stored_external_ids."""
  rows = await _rows_by_external_id(session, company_id, "*", external_ids, "Stored row read for the re-read failed")
  return {r["external_id"]: r for r in rows if r["external_id"]}


def _same_ore(a: Any, b: Any) -> bool:
  return a is not None and b is not None and amount_to_ore(a) == amount_to_ore(b)


def _trimmed(value: Any) -> str | None:
  return js_trim(value or "") or None


_FILLED_KEYS = ("counterparty_account", "counterparty_iban", "counterparty_org_number", "end_to_end_id")


def enrichment_patch(stored: Mapping[str, Any], raw: Mapping[str, Any], now: str) -> tuple[dict[str, Any] | None, bool]:
  """enrichmentPatch: what a re-read row adds to its stored row (None when nothing), and whether a matching key changed
  (the reference, the end-to-end id or the counterparty), which is what warrants re-running the suggestion passes. Pure.

  The reference when the bank now sends one that differs; the counterparty's name likewise when the stored name came from
  the same feed (a bank may name only the payment type before its daily enrichment, "UTLANDSBETALNING", and the payee
  after), while a name another feed stored stands; the counterparty's account, IBAN and organisationsnummer, the end-to-end
  id and the merchant category only where the stored row has none; the instructed amount and currency of a foreign purchase,
  the balance after and the enriched flag whenever the bank reports them; the bank's rate only on a SEK account (a
  foreign-currency account keeps the Riksbanken SEK rate). enriched_at is `now` when the flag turns true; a true flag never
  turns false again. NEVER: amount, date, description, original_description, title_edited_at, any booking anchor,
  is_ignored, category."""
  patch: dict[str, Any] = {}

  reference = _trimmed(raw.get("reference"))
  if reference is not None and reference != stored.get("reference"):
    patch["reference"] = reference
  merchant_name = _trimmed(raw.get("merchant_name"))
  same_feed = bool(stored.get("import_source")) and stored["import_source"] == raw.get("import_source")
  if merchant_name is not None and (_trimmed(stored.get("merchant_name")) != merchant_name if same_feed else stored.get("merchant_name") is None):
    patch["merchant_name"] = merchant_name
  for column in _FILLED_KEYS:
    value = _trimmed(raw.get(column))
    if value is not None and stored.get(column) is None:
      patch[column] = value
  keys_changed = bool(patch)
  if stored.get("mcc_code") is None and raw.get("mcc_code") is not None:
    patch["mcc_code"] = raw["mcc_code"]

  row_currency = (raw.get("currency") or stored.get("currency") or "SEK").upper()
  instructed_currency = (_trimmed(raw.get("instructed_currency")) or "").upper() or None
  if raw.get("instructed_amount") is not None and instructed_currency is not None and instructed_currency != row_currency:
    if not _same_ore(stored.get("instructed_amount"), raw["instructed_amount"]):
      patch["instructed_amount"] = raw["instructed_amount"]
    if stored.get("instructed_currency") != instructed_currency:
      patch["instructed_currency"] = instructed_currency
    rate, stored_rate = raw.get("exchange_rate"), stored.get("exchange_rate")
    if row_currency == "SEK" and rate is not None and (stored_rate is None or to_double(stored_rate) != to_double(rate)):
      patch["exchange_rate"] = rate
  if raw.get("balance_after") is not None and not _same_ore(stored.get("balance_after"), raw["balance_after"]):
    patch["balance_after"] = raw["balance_after"]
  enriched = raw.get("is_enriched")
  if enriched is not None and enriched is not stored.get("is_enriched") and stored.get("is_enriched") is not True:
    patch["is_enriched"] = enriched
    if enriched:
      patch["enriched_at"] = now
  return patch or None, keys_changed


def _now_iso() -> str:
  """`new Date().toISOString()`."""
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _bucket_count(counts: dict[str, int], key: str) -> None:
  counts[key] = counts.get(key, 0) + 1


def rekey_incoming_external_ids(
  rows: Sequence[Mapping[str, Any]], existing_maps: ExistingTransactionMaps, stable_external_ids: bool = False
) -> list[dict[str, Any]]:
  """rekeyIncomingExternalIds: stable (date, öre, index) ids name a transaction only while its bucket's set of rows never
  changes, so they are re-keyed against the stored rows before any dedup layer runs (reconcile_stable_external_ids). The
  rows in input order. An id that IS the booking's identity (IngestOptions.stableExternalIds) is never re-keyed: pairing
  it with a stored row by description would turn a new booking into a Layer-1 hit."""
  if stable_external_ids:
    return [dict(raw) for raw in rows]
  stored_entries = [entry for bucket in (existing_maps.booked, existing_maps.unbooked_imported) for entries in bucket.values() for entry in entries]
  reconciled = reconcile_stable_external_ids(
    [
      {
        "external_id": raw.get("external_id"),
        "description": normalize_imported_description(raw.get("description")),
        "source": raw.get("import_source"),
        "bankConnectionId": raw.get("bank_connection_id"),
        "providerTransactionId": raw.get("provider_transaction_id"),
      }
      for raw in rows
    ],
    stored_entries,
  )
  return [dict(raw) if new_id == raw.get("external_id") else {**raw, "external_id": new_id} for raw, new_id in zip(rows, reconciled, strict=True)]


@dataclass
class IngestDedupState:
  """Everything decide_ingest_row needs, fixed before the first row is decided. The per-bucket counts are filled for
  import-feed batches only."""

  existing_maps: ExistingTransactionMaps
  # Stored external_id -> stored row id, for the ids this batch carries.
  stored_external_ids: Mapping[str, str | None]
  cash_account_id: str | None
  physical_key_by_id: Mapping[str, str]
  # The first row's import_source: every row in one call shares a channel.
  batch_source: str | None
  batch_is_import_feed: bool
  # IngestOptions.stableExternalIds: the batch's ids identify bookings.
  stable_external_ids: bool
  incoming_by_bucket: dict[str, int] = field(default_factory=dict)
  # Stored rows from a DIFFERENT feed.
  cross_source_stored_by_bucket: dict[str, int] = field(default_factory=dict)
  # Incoming rows Layer 1 will not reconcile.
  unmatched_incoming_by_bucket: dict[str, int] = field(default_factory=dict)
  # Guarded booked hand-entered candidates.
  booked_hand_entered_by_bucket: dict[str, int] = field(default_factory=dict)

  def same_account(self, entry: BucketEntry) -> bool:
    return cash_accounts_service.same_cash_account(self.cash_account_id, entry["cashAccountId"], self.physical_key_by_id)


def build_ingest_dedup_state(
  rows: Sequence[Mapping[str, Any]],
  existing_maps: ExistingTransactionMaps,
  stored_external_ids: Mapping[str, str | None],
  account: BatchCashAccount,
  stable_external_ids: bool = False,
) -> IngestDedupState:
  """buildIngestDedupState: the per-batch facts the row decisions depend on, over rows already re-keyed. It mutates
  `existing_maps` once, to reserve the stored rows Layer 1 accounts for.

  A cross-channel mirror is a (date, öre) bucket where the incoming rows equal the stored rows from a DIFFERENT feed: the
  same real transactions arriving once per channel, whose descriptions need not agree. The same symmetry runs against
  BOOKED hand-entered rows (the user booked by hand before the feed delivered), counted separately so a hand-entered twin
  never breaks the feeds' symmetry."""
  batch_source = rows[0].get("import_source") if rows else None
  state = IngestDedupState(
    existing_maps=existing_maps,
    stored_external_ids=stored_external_ids,
    cash_account_id=account.cash_account_id,
    physical_key_by_id=account.physical_key_by_id,
    batch_source=batch_source,
    batch_is_import_feed=is_imported_transaction({"import_source": batch_source}),
    stable_external_ids=stable_external_ids,
  )
  currency_by_bucket: dict[str, Any] = {}
  if state.batch_is_import_feed:
    for raw in rows:
      k = content_bucket_key(raw["date"], raw["amount"])
      _bucket_count(state.incoming_by_bucket, k)
      currency = raw.get("currency")
      if currency_by_bucket.setdefault(k, currency) != currency:
        currency_by_bucket[k] = _MIXED_CURRENCIES
    for bucket in (existing_maps.booked, existing_maps.unbooked_imported):
      for k, entries in bucket.items():
        for entry in entries:
          # A row the feed reads as not booked is no mirror twin.
          if entry["isImportFeed"] and entry["source"] != batch_source and not entry.get("notBooked"):
            _bucket_count(state.cross_source_stored_by_bucket, k)

  # A stored row an incoming id names is accounted for by Layer 1: take it out of the content buckets BEFORE any row is
  # decided, so counting semantics hold across both layers, independent of batch order.
  for raw in rows:
    if raw.get("external_id") in stored_external_ids:
      consume_by_external_id(existing_maps, raw["external_id"])

  if not state.batch_is_import_feed:
    return state

  # The honest per-bucket count of rows reaching the content layer: a Layer-1 duplicate must not inflate the
  # hand-entered mirror's symmetry.
  for raw in rows:
    if raw.get("external_id") not in stored_external_ids:
      _bucket_count(state.unmatched_incoming_by_bucket, content_bucket_key(raw["date"], raw["amount"]))

  # Booked-hand-entered mirror candidates, counted with the SAME guards the consume step applies (account
  # compatibility + currency), so an unconsumable twin can never switch the mirror on.
  for k, entries in existing_maps.booked.items():
    # No incoming rows in this bucket, or they disagree on currency: the hand-entered mirror stays off there.
    if k not in currency_by_bucket or currency_by_bucket[k] is _MIXED_CURRENCIES:
      continue
    bucket_currency = currency_by_bucket[k]
    for entry in entries:
      if entry["isImportFeed"] or not state.same_account(entry):
        continue
      if entry["currency"] is not None and bucket_currency is not None and entry["currency"] != bucket_currency:
        continue
      _bucket_count(state.booked_hand_entered_by_bucket, k)
  return state


def is_other_booking_of_same_feed(state: IngestDedupState, raw: Mapping[str, Any], entry: BucketEntry) -> bool:
  """isOtherBookingOfSameFeed: identity beats content. True when the ids alone prove that a stored row is a DIFFERENT
  booking than the incoming one: the feed stated that its external_ids are per-booking references
  (IngestOptions.stableExternalIds), and the same feed (import_source and bank connection) named the stored row under
  another id. Where the ids cannot speak (another channel, a stored row without an id, no statement, no feed label) this is
  False and content plus count decide."""
  if not state.stable_external_ids:
    return False
  feed = raw.get("import_source")
  if not is_imported_transaction({"import_source": feed}):
    return False
  return (
    entry["source"] == feed
    and entry["bankConnectionId"] == _text(raw.get("bank_connection_id"))
    and entry["externalId"] is not None
    and entry["externalId"] != raw.get("external_id")
  )


@dataclass(frozen=True)
class IngestRowSkip:
  reason: IngestSkipReason
  # The stored row that stands for the incoming one.
  matched_external_id: str | None
  matched_transaction_id: str | None
  # The consumed content twin; None for an external_id match.
  twin: BucketEntry | None


def decide_ingest_row(state: IngestDedupState, raw: Mapping[str, Any], description: str) -> IngestRowSkip | None:
  """decideIngestRow: skip one incoming row as already stored, or None to insert it. Rows are decided in input order,
  each exactly once: a content match CONSUMES its stored twin (N stored twins dedup exactly N incoming rows).
  `description` is the row's normalized description.

  Layer 1: the external_id is stored. Layer 2, against booked rows (any source) and then unbooked import-feed rows of the
  same (date, öre) bucket: a bridging description (longest first), else the cross-channel mirror, else the
  booked-hand-entered mirror. All three sit behind the account, currency (a null on either side stays compatible) and
  identity guards."""
  external_id = raw.get("external_id")
  if external_id in state.stored_external_ids:
    return IngestRowSkip("external_id_match", external_id, state.stored_external_ids[external_id], None)

  bucket_key = content_bucket_key(raw["date"], raw["amount"])
  currency = raw.get("currency")
  cross_count = state.cross_source_stored_by_bucket.get(bucket_key, 0)
  cross_source_mirror = state.batch_is_import_feed and cross_count > 0 and state.incoming_by_bucket.get(bucket_key) == cross_count
  hand_count = state.booked_hand_entered_by_bucket.get(bucket_key, 0)
  hand_entered_mirror = state.batch_is_import_feed and hand_count > 0 and state.unmatched_incoming_by_bucket.get(bucket_key) == hand_count

  def consume_bridging_twin(bucket: DescBucket) -> BucketEntry | None:
    entries = bucket.get(bucket_key)
    if not entries:
      return None
    best_idx = -1
    best_len = -1
    cross_idx = -1
    hand_idx = -1
    for i, entry in enumerate(entries):
      if not state.same_account(entry):
        continue
      # The bucket key carries no currency: a known mismatch means two different movements.
      if not (entry["currency"] is None or currency is None or entry["currency"] == currency):
        continue
      if is_other_booking_of_same_feed(state, raw, entry):
        continue
      if descriptions_bridge(description, entry["desc"]) and _js_len(entry["desc"]) > best_len:
        best_idx = i
        best_len = _js_len(entry["desc"])
      if cross_idx == -1 and cross_source_mirror and entry["isImportFeed"] and entry["source"] != state.batch_source and not entry.get("notBooked"):
        cross_idx = i
      if hand_idx == -1 and hand_entered_mirror and not entry["isImportFeed"]:
        hand_idx = i
    idx = best_idx if best_idx != -1 else cross_idx if cross_idx != -1 else hand_idx
    return None if idx == -1 else entries.pop(idx)

  if (twin := consume_bridging_twin(state.existing_maps.booked)) is not None:
    return IngestRowSkip("content_match_booked", twin["externalId"], twin["id"], twin)
  if (twin := consume_bridging_twin(state.existing_maps.unbooked_imported)) is not None:
    return IngestRowSkip("content_match_unbooked", twin["externalId"], twin["id"], twin)
  return None


async def ingest_transactions(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  raw_transactions: Sequence[RawTransaction] | Sequence[Mapping[str, Any]],
  options: IngestOptions | Mapping[str, Any] | None = None,
) -> IngestResult:
  """ingestTransactions: dedupe, insert, suggest matches and (development/testing only) auto-categorize a batch of
  raw transactions; the IngestResult totals. Raises for a bank route that does not match the batch, a refused read of the
  stored external_ids, a cash-account read or route check that fails on the bank route, a refused re-enable of the
  settlement account, and a refused bank adoption. A bank-feed row in another currency than its route's account is set
  aside and counted in `other_currency`, never inserted there (crm#1767). A refused insert is counted in `errors` (the first one in
  `first_error`); an external_id another writer stored mid-batch counts as a duplicate."""
  opts: Mapping[str, Any] = options or {}
  raws: list[dict[str, Any]] = [dict(r) for r in raw_transactions]
  route = opts.get("bankRoute")
  other_currency: dict[str, int] = {}
  if route:
    # A batch for another connection or ledger account is a caller bug.
    if opts.get("settlementAccount") != route["ledgerAccount"] or any(raw.get("bank_connection_id") != route["connectionId"] for raw in raws):
      raise RuntimeError("Bank ingest context does not match the fetched batch")
    in_route_currency: list[dict[str, Any]] = []
    for raw in raws:
      currency = js_trim(raw.get("currency") or "").upper() or "NONE"
      if currency == route["currency"]:
        in_route_currency.append(raw)
      else:
        other_currency[currency] = other_currency.get(currency, 0) + 1
    raws = in_route_currency
  duplicates_by_reason: dict[IngestSkipReason, int] = {"external_id_match": 0, "content_match_booked": 0, "content_match_unbooked": 0}
  skipped: list[IngestSkippedRow] = []
  result: IngestResult = {
    "imported": 0,
    "duplicates": 0,
    "duplicates_by_reason": duplicates_by_reason,
    "skipped": skipped,
    "reconciled": 0,
    "auto_categorized": 0,
    "auto_matched_invoices": 0,
    "errors": 0,
    "transaction_ids": [],
    "enriched_updated": 0,
  }

  def record_skip(external_id: str, reason: IngestSkipReason, matched_external_id: str | None, matched_transaction_id: str | None) -> None:
    """Every row judged already stored goes through here, so the count, the per-reason split and the per-row list never
    disagree. `external_id` is the id the caller sent (before re-keying)."""
    result["duplicates"] += 1
    duplicates_by_reason[reason] += 1
    skipped.append({"external_id": external_id, "reason": reason, "matched_external_id": matched_external_id, "matched_transaction_id": matched_transaction_id})

  ingest_log = log.bind(companyId=str(company_id))
  if route and other_currency:
    result["other_currency"] = other_currency
    # Codes and counts only, never an amount.
    ingest_log.warning(
      "bank rows in another currency than the account set aside",
      connectionId=route["connectionId"],
      accountCurrency=route["currency"],
      otherCurrency=other_currency,
      kept=len(raws),
    )

  existing_maps = await build_existing_transaction_maps(session, company_id, raws, opts.get("isNotBooked"))

  # The ids the caller sent are kept for the per-row report.
  submitted_external_ids = [raw.get("external_id") for raw in raws]
  stable_external_ids = opts.get("stableExternalIds") is True
  raws = rekey_incoming_external_ids(raws, existing_maps, stable_external_ids)

  # Behind FORTKNOX_INGEST_PACKAGE_GATING (off: no read, every matcher runs): the packages switched off with nothing open skip
  # their matchers, and the pools only those matchers read stay empty.
  gate = await read_ingest_package_gate(session, company_id, INGEST_MATCHERS) if ingest_package_gating_enabled() else RUN_EVERY_MATCHER
  # The open customer invoices, read once for the batch on the first income row (an all-expense batch never reads them). A failed
  # read is not kept: the next income row tries again.
  customer_invoice_pool: Mapping[str, Any] | None = {"invoices": []} if gate.skips(INGEST_POOL_OWNERS["customer_invoices"]) else None

  async def customer_invoices() -> Mapping[str, Any]:
    nonlocal customer_invoice_pool
    if customer_invoice_pool is None:
      customer_invoice_pool = await OPEN_INVOICES.load_customer_invoice_pool(session, company_id)
    return cast(Mapping[str, Any], customer_invoice_pool)

  async def update_transaction(transaction_id: str, values: Mapping[str, Any]) -> Mapping[str, Any] | None:
    return await _update_transaction(session, transaction_id, values)

  async def log_match(transaction_id: str, action: str, match_opts: Mapping[str, Any]) -> None:
    await invoices_service.log_match_event(session, user_id, transaction_id, action, match_opts)

  # What each suggestion pass did in this batch: counts only, never ids or amounts.
  pass_hits: dict[str, dict[str, int]] = {}

  def tally_pass(pass_: str, outcome: PassOutcome) -> None:
    pass_hits.setdefault(pass_, {"explained": 0, "hinted": 0, "failed": 0})[outcome] += 1

  reread_passes = 0
  # What each row claimed, so no two rows are offered the same invoice, order or begäran, and the open invoice pools.
  claims = IngestClaims()
  batch = IngestBatch(
    session=session,
    company_id=company_id,
    user_id=user_id,
    options=opts,
    log=ingest_log,
    result=result,
    claims=claims,
    pools=IngestPools(customer_invoices=customer_invoices, supplier_invoices=[]),
    update_transaction=update_transaction,
    log_match=log_match,
  )
  matchers = IngestMatcherRun(gate_ingest_matchers(INGEST_MATCHERS, gate), batch, tally_pass)

  # rawInsertOnly (viewer imports) skips the supplier-invoice pool, the matchers' reads and the exchange rates.
  exchange_rates_by_date: dict[str, dict[str, Any]] = {}
  if not opts.get("rawInsertOnly"):
    if not gate.skips(INGEST_POOL_OWNERS["supplier_invoices"]):
      batch.pools.supplier_invoices = await _unpaid_supplier_invoices(session, company_id)
    await matchers.prepare()
    exchange_rates_by_date = await _exchange_rates_by_date(session, raws)

  stored_external_ids = await fetch_stored_external_ids(session, company_id, [raw.get("external_id") for raw in raws])

  # The stored rows an Open Payments re-read may update, whole. Other feeds skip their Layer-1 duplicates and never pay for
  # this read. A failed read costs the update only: the next sync re-reads the same window.
  stored_ids_of_batch = [external_id for raw in raws if (external_id := raw.get("external_id")) in stored_external_ids]
  enrichable: dict[str, dict[str, Any]] = {}
  if raws and stored_ids_of_batch and feed_rereads_stored_rows(INGEST_FEEDS, raws[0].get("import_source")):
    try:
      enrichable = await fetch_stored_enrichment_rows(session, company_id, cast(list[str], stored_ids_of_batch))
    except DatabaseError as err:
      ingest_log.warning("stored rows of the re-read unreadable: the re-read rows stay as stored", storedIds=len(stored_ids_of_batch), error=error_message(err))

  # The cash account this batch settled on, resolved once.
  account = await read_batch_cash_account(session, company_id, opts.get("settlementAccount"))
  if account.error is not None and route:
    raise RuntimeError(f"Bank ingest account read failed: {_refusal(account.error)['message']}")
  cash_account_id = account.cash_account_id
  if opts.get("settlementAccount"):
    # An account the company turned off as unused comes back on before rows land on it (no-op for an enabled account
    # and one a bank connection holds; refuses a disabled invoice payee).
    if route:
      if cash_account_id != route["cashAccountId"]:
        raise RuntimeError("Bank ingest account changed; reload the route")
    elif account.bound_row is not None:
      await cash_accounts_service.reenable_if_unused(session, company_id, account.bound_row)

  dedup = build_ingest_dedup_state(raws, existing_maps, stored_external_ids, account, stable_external_ids)

  # A batch that names no settlement account binds each inserted row to the company's default account in its currency
  # (crm#1171), read once per currency and connection. A named account that resolves to no row stays unbound, and the dedup
  # above still treats the batch as unbound.
  default_cash_account_ids: dict[tuple[str, str | None], str | None] = {}

  async def row_cash_account_id(raw: Mapping[str, Any]) -> str | None:
    if opts.get("settlementAccount"):
      return cash_account_id
    key = ((raw.get("currency") or "SEK").upper(), raw.get("bank_connection_id") or None)
    if key not in default_cash_account_ids:
      default = await cash_accounts_service.resolve_default_cash_account(session, company_id, *key)
      default_cash_account_ids[key] = default["id"] if default else None
    return default_cash_account_ids[key]

  # The company's auto_book_customer_payments switch, read on the batch's first deposit split it could book (crm#2226).
  auto_book_switch: bool | None = None

  async def customer_payment_auto_book() -> bool:
    nonlocal auto_book_switch
    if auto_book_switch is None:
      try:
        async with session.begin_nested():
          auto_book_switch = await DEPOSIT_SPLIT_BOOKING.is_on(session, company_id)
      except PortStub:
        raise
      except Exception as err:
        ingest_log.warning("auto-book switch unreadable; deposit splits stay suggestions", error=error_message(err))
        auto_book_switch = False
    return auto_book_switch

  async def auto_book_split(
    tx: Mapping[str, Any], parts: Sequence[Mapping[str, Any]], suggestions: Sequence[Mapping[str, Any]], invoices: Sequence[Mapping[str, Any]]
  ) -> None:
    """Book a complete deposit split whose every part names its invoice by OCR, as one samlingsverifikat nobody confirmed, when the
    company asked for it. A refusal or a failure leaves the split's suggestion as it is."""
    try:
      async with session.begin_nested():
        allocations = DEPOSIT_SPLIT_BOOKING.allocations(parts, suggestions, invoices)
        if not allocations or not await customer_payment_auto_book():
          return
        booked = await DEPOSIT_SPLIT_BOOKING.book({"session": session, "company_id": company_id, "user_id": user_id, "log": ingest_log}, tx["id"], allocations)
    except PortStub:
      raise
    except Exception as err:
      ingest_log.warning("deposit split auto-booking failed; the suggestion stands", transactionId=tx["id"], error=error_message(err))
      return
    if booked["ok"]:
      result["auto_booked_payments"] = result.get("auto_booked_payments", 0) + 1
      ingest_log.info("deposit split booked by its OCR references", transactionId=tx["id"], journalEntryId=booked["journalEntryId"], parts=len(allocations))
    else:
      ingest_log.info("deposit split left as a suggestion", transactionId=tx["id"], code=booked["code"])

  async def store_parts_for_row(tx: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    """The Bankgirot split of an Open Payments row (raw.parts): stored beside the row, replacing what it had, with the open invoice
    behind each part suggested for a row a person has not yet decided. True exactly when the split explains the whole row, so the
    caller skips the single-invoice passes and the mapping engine. A deposit whose every part names its invoice by OCR is booked as
    one samlingsverifikat when the company switched auto_book_customer_payments on; everything else is a suggestion. A failure leaves
    the row as it was and never fails the batch."""
    parts = raw.get("parts")
    if not parts or not feed_carries_splits(INGEST_FEEDS, raw.get("import_source")):
      return False
    try:
      async with session.begin_nested():
        inbound, outbound = _is_positive(tx["amount"]), _is_negative(tx["amount"])
        is_open = not opts.get("rawInsertOnly") and _is_undecided(tx)
        customer_pool = (await customer_invoices())["invoices"] if is_open and inbound else None
        pools: dict[str, Any] | None = None
        if is_open:
          excluded: Collection[str] = claims.ids("customer_invoice" if inbound else "supplier_invoice")
          pools = {
            "customerInvoices": customer_pool or [],
            "supplierInvoices": batch.pools.supplier_invoices if outbound else [],
            "excludeInvoiceIds": excluded,
          }
        split = await parts_apply.apply_transaction_split(session, {"companyId": company_id, "userId": user_id, "tx": tx, "parts": parts, "pools": pools})
        suggestions = split["suggestions"]
        if not split["complete"] or not suggestions:
          return False
    except PortStub:
      raise
    except Exception as err:
      tally_pass("bankgiro-split", "failed")
      ingest_log.warning("bank transaction parts not stored; the row keeps no split", transactionId=tx["id"], parts=len(parts), error=error_message(err))
      return False
    # The split claims its invoices for the batch: no other row's single hint may name them, and a supplier invoice leaves the
    # heuristics' pool.
    for suggestion in suggestions:
      if suggestion["suggested_invoice_id"]:
        claims.add("customer_invoice", suggestion["suggested_invoice_id"])
      if suggestion["suggested_supplier_invoice_id"]:
        claims.add("supplier_invoice", suggestion["suggested_supplier_invoice_id"])
        batch.pools.drain_supplier_invoice(suggestion["suggested_supplier_invoice_id"])
    result["auto_matched_invoices"] += 1
    tally_pass("bankgiro-split", "explained")
    if customer_pool is not None:
      await auto_book_split(tx, parts, suggestions, customer_pool)
    return True

  async def enrich_stored_row(stored: Mapping[str, Any], raw: Mapping[str, Any]) -> None:
    """An Open Payments re-read of a stored row: write what the bank added, count it, store the split it carries, and give a
    still-open row whose matching keys changed the matchers that take a re-read. Best effort: a failure leaves the row as it was and
    never fails the batch."""
    nonlocal reread_passes
    patch, keys_changed = enrichment_patch(stored, raw, _now_iso())
    merged: Mapping[str, Any] = stored
    if patch is not None:
      update_error = await _update_transaction(session, stored["id"], patch)
      if update_error is not None:
        ingest_log.warning(
          "enrichment on re-read not stored; row kept as it was", transactionId=stored["id"], columns=list(patch), error=update_error["message"]
        )
        return
      result["enriched_updated"] = result.get("enriched_updated", 0) + 1
      merged = {**stored, **patch}
    # The split travels with the re-read whether or not the row's own fields changed: the parts mirror the bank's latest word.
    complete_split = await store_parts_for_row(merged, raw)
    if patch is None or not keys_changed:
      return
    ingest_log.info(
      "enrichment on re-read: matching keys changed",
      transactionId=stored["id"],
      columns=list(patch),
      booked=bool(stored["journal_entry_id"] or stored["invoice_id"] or stored["supplier_invoice_id"]),
    )
    # The passes only for a row a person has not yet decided, and not a viewer's raw import. A complete split explained it already.
    if opts.get("rawInsertOnly") or complete_split or not _is_undecided(merged):
      return
    reread_passes += 1
    await matchers.match(IngestRow(tx=merged, raw=raw, reread=True))

  # Inserted inbound rows, for the matchers' finish (the collections sweep).
  inbound_ids: list[str] = []

  for index, raw in enumerate(raws):
    # The normalized FULL source title: the content-dedup key and original_description. The working title is the
    # classifier's displayTitle (the trailing channel phrase stripped), a prefix of it.
    description = normalize_imported_description(raw.get("description"))
    # Classification is a FEED-row concept: a user-created row carries a user-authored title.
    is_user_created_source = not is_imported_transaction({"bank_connection_id": raw.get("bank_connection_id"), "import_source": raw.get("import_source")})
    if is_user_created_source:
      method: str | None = None
      display_title = description
    else:
      classified = transaction_method.classify_transaction_method(
        {
          "description": description,
          "bankTransactionCode": raw.get("bank_transaction_code"),
          "proprietaryBankTransactionCode": raw.get("proprietary_bank_transaction_code"),
          "mccCode": raw.get("mcc_code"),
          "explicitMethod": raw.get("transaction_method"),
        }
      )
      method = classified["method"]
      display_title = classified["displayTitle"]

    # 1 + 1b/1c. Already stored? Decided by the function the previews share.
    bucket_key = content_bucket_key(raw["date"], raw["amount"])
    raw_currency = raw.get("currency")
    skip = decide_ingest_row(dedup, raw, description)
    if skip is not None:
      record_skip(cast(str, submitted_external_ids[index]), skip.reason, skip.matched_external_id, skip.matched_transaction_id)
      consumed_twin = skip.twin
      if consumed_twin is None:
        stored_row = enrichable.get(raw.get("external_id") or "")
        if stored_row is not None:
          try:
            await enrich_stored_row(stored_row, raw)
          except PortStub:
            raise
          except Exception as err:
            ingest_log.warning("enrichment on re-read failed; the batch continues", transactionId=stored_row["id"], error=error_message(err))
        continue
      # The operator's per-row record of WHICH affärshändelse this judgement call dropped, and against what.
      ingest_log.info(
        "import dedup: content-bridge duplicate skipped",
        decision="content-bridge",
        mode="enforced",
        reason=skip.reason,
        bucket=bucket_key,
        incomingExternalId=raw.get("external_id"),
        incomingDescription=description,
        incomingAmount=raw["amount"],
        incomingCurrency=raw_currency,
        incomingSource=raw.get("import_source"),
        cashAccountId=cash_account_id,
        matchedStoredId=consumed_twin["id"],
        matchedStoredExternalId=consumed_twin["externalId"],
        matchedStoredSource=consumed_twin["source"],
        matchedStoredDescription=consumed_twin["desc"],
        matchedStoredCurrency=consumed_twin["currency"],
        matchedStoredCashAccountId=consumed_twin["cashAccountId"],
      )
      # Persist the hand-mirror adoption: bind the account-unbound hand row to this batch's account, so it can never
      # consume a feed row on another account in a later sync.
      if not consumed_twin["isImportFeed"] and consumed_twin["id"] is not None and consumed_twin["cashAccountId"] is None and cash_account_id is not None:
        if route:
          try:
            async with session.begin_nested():
              from api.transactions import ingest_route as bank_ingest_route  # the route module imports the cash-account stack

              adopted_id: str | None = await bank_ingest_route.bind_bank_transaction_rpc(
                session,
                company_id,
                route["connectionId"],
                route["accountUid"],
                route["currency"],
                route["token"],
                consumed_twin["id"],
                raw["date"],
                raw["amount"],
              )
          except (CashAccountRpcError, DBAPIError) as e:
            raise RuntimeError(f"Bank transaction adoption failed: {_refusal(e)['message']}") from e
          if not adopted_id:
            raise RuntimeError("Bank transaction adoption failed: missing acknowledgement")
          continue
        try:
          async with session.begin_nested():
            await session.execute(
              text("UPDATE transactions SET cash_account_id = :ca WHERE id = :id AND company_id = :c AND cash_account_id IS NULL"),
              {"ca": cash_account_id, "id": consumed_twin["id"], "c": company_id},
            )
        except DBAPIError as stamp_error:
          ingest_log.warning(
            "hand-mirror adoption stamp failed; row stays unbound",
            transactionId=consumed_twin["id"],
            cashAccountId=cash_account_id,
            error=_refusal(stamp_error)["message"],
          )
      continue

    # 2. Insert (with the SEK conversion for foreign currencies).
    rate_info = exchange_rates_by_date.get(f"{raw.get('currency')}|{raw['date']}") if raw.get("currency") and raw.get("currency") != "SEK" else None
    amount_sek = sek_of_foreign(_amount(raw["amount"]), rate_info["rate"]) if rate_info and raw["amount"] is not None else None
    # A purchase made in another currency than the account's (the bank's enrichment): the instructed amount and currency
    # travel on any account; the bank's rate only on a SEK account, where exchange_rate has no Riksbanken meaning.
    raw_code = raw["currency"].upper() if raw.get("currency") else None
    instructed_currency = (raw.get("instructed_currency") or "").upper() or None
    foreign_purchase = raw.get("instructed_amount") is not None and instructed_currency is not None and instructed_currency != raw_code
    bank_rate = raw.get("exchange_rate") if foreign_purchase and raw_code == "SEK" else None
    insert_payload: dict[str, Any] = {
      "company_id": str(company_id),
      "user_id": str(user_id),
      "bank_connection_id": _or_null(raw.get("bank_connection_id")),
      "cash_account_id": await row_cash_account_id(raw),
      "external_id": raw.get("external_id"),
      "date": raw["date"],
      "description": display_title,
      "original_description": description,
      "transaction_method": method,
      "bank_transaction_code": _or_null(raw.get("bank_transaction_code")),
      "proprietary_bank_transaction_code": _or_null(raw.get("proprietary_bank_transaction_code")),
      "amount": _amount(raw["amount"]),
      "currency": raw.get("currency"),
      "amount_sek": amount_sek,
      "exchange_rate": rate_info["rate"] if rate_info and rate_info.get("rate") is not None else bank_rate,
      "exchange_rate_date": rate_info["date"] if rate_info and rate_info.get("date") is not None else None,
      "category": "uncategorized",
      "is_business": None,
      "mcc_code": _or_null(raw.get("mcc_code")),
      "merchant_name": _or_null(raw.get("merchant_name")),
      "reference": _or_null(raw.get("reference")),
      "import_source": _or_null(raw.get("import_source")),
      # Batch link for "undo this import": only the bank-file import paths pass it.
      "bank_file_import_id": opts.get("bankFileImportId"),
      "counterparty_iban": _or_null(raw.get("counterparty_iban")),
      "counterparty_account": _or_null(raw.get("counterparty_account")),
      "value_date": _or_null(raw.get("value_date")),
      "end_to_end_id": _or_null(raw.get("end_to_end_id")),
      "provider_transaction_id": _or_null(raw.get("provider_transaction_id")),
      "raw_document_id": _or_null(raw.get("raw_document_id")),
      "counterparty_org_number": _or_null(raw.get("counterparty_org_number")),
      "billing_country": _or_null(raw.get("billing_country")),
      "card_country": _or_null(raw.get("card_country")),
      "instructed_amount": raw["instructed_amount"] if foreign_purchase else None,
      "instructed_currency": instructed_currency if foreign_purchase else None,
      "balance_after": raw.get("balance_after"),
      "is_enriched": raw.get("is_enriched"),
      # When the row arrives enriched it took its enriched version now; a re-read that flips the flag later stamps it then.
      "enriched_at": _now_iso() if raw.get("is_enriched") is True else None,
    }
    # Named only on a Managed Payments row: every other row takes the column default (False).
    if raw.get("stripe_managed_payments") is True:
      insert_payload["stripe_managed_payments"] = True
    # supabase-js drops undefined keys, so PostgREST left those columns to their defaults (currency 'SEK').
    for key in ("external_id", "currency"):
      if key not in raw:
        del insert_payload[key]
    new_transaction: dict[str, Any] | None = None
    insert_error: _Refusal | None = None
    try:
      async with session.begin_nested():
        if route:
          from api.transactions import ingest_route as bank_ingest_route

          new_transaction = _row(
            await bank_ingest_route.insert_bank_transaction_rpc(
              session, company_id, user_id, route["connectionId"], route["accountUid"], route["currency"], route["token"], insert_payload
            )
          )
        else:
          new_transaction = await _insert_transaction(session, _insert_columns(insert_payload))
    except (CashAccountRpcError, DBAPIError) as e:
      insert_error = _refusal(e)

    if insert_error is not None or not new_transaction:
      # Layer 1 settled by the unique index instead of the pre-fetch: another writer of the same feed committed this
      # external_id after the batch read the stored ids. A duplicate, not a failed batch.
      if _is_external_id_conflict(insert_error):
        record_skip(cast(str, submitted_external_ids[index]), "external_id_match", raw.get("external_id"), None)
        ingest_log.warning(
          "import dedup: external_id stored concurrently, skipped as duplicate",
          decision="external-id-conflict",
          mode="enforced",
          bucket=bucket_key,
          incomingExternalId=raw.get("external_id"),
          incomingSource=raw.get("import_source"),
          cashAccountId=cash_account_id,
        )
        continue
      result["errors"] += 1
      if "first_error" not in result and insert_error is not None:
        result["first_error"] = {
          "message": insert_error["message"],
          "code": insert_error["code"],
          "details": insert_error["details"],
          "hint": insert_error["hint"],
        }
      continue

    result["imported"] += 1
    result["transaction_ids"].append(new_transaction["id"])

    if _is_positive(new_transaction.get("amount")):
      inbound_ids.append(new_transaction["id"])

    # The Bankgirot split, when the row carries one: stored beside the row whatever follows.
    complete_split = await store_parts_for_row(new_transaction, raw)
    # A complete split explains the row: a single-invoice hint or an auto-categorised voucher would contradict it.
    if opts.get("rawInsertOnly") or complete_split:
      continue

    # Reconciliation against existing GL lines is intentionally NOT run on import (a manual operation now).

    # 3. The suggestion passes, in their order. A row one of them explains skips the mapping engine.
    if await matchers.match(IngestRow(tx=new_transaction, raw=raw, reread=False)):
      continue

    # 4. Mapping rules for auto-categorization: development and testing only (users book each transaction explicitly
    # on the deployed app).
    if _auto_book_enabled() and not opts.get("skipAutoCategorization"):
      try:
        async with session.begin_nested():
          mapping_result = await mapping_engine.evaluate_mapping_rules(
            session,
            company_id,
            new_transaction,
            await entity_type_module.resolve_company_entity_type(session, company_id),
            opts.get("settlementAccount"),
          )
          if mapping_result["confidence"] >= 0.8 and not mapping_result.get("requires_review"):
            # Booked on arrival by a confident mapping rule: nobody chose it.
            rule_id = (mapping_result.get("rule") or {}).get("id")
            basis = bookkeeping_service.link_basis_columns(
              "system_derived", {**({"rule_id": rule_id} if rule_id else {}), "score": mapping_result["confidence"]}
            )
            # The business event (posting port pilot) carries the basis the row is stamped with. No category: booked without one.
            journal_entry = await transaction_entries.create_transaction_journal_entry(
              session, company_id, user_id, new_transaction, mapping_result, options={"businessEvent": {"linkBasis": basis}}
            )
            if journal_entry:
              await _update_transaction(
                session, new_transaction["id"], {"journal_entry_id": journal_entry["id"], "is_business": not mapping_result.get("default_private"), **basis}
              )
              # Upsert the counterparty template (auto-learned, lower confidence).
              try:
                async with session.begin_nested():
                  await counterparty_templates.upsert_counterparty_template(session, company_id, new_transaction, mapping_result, "auto_learned")
              except PortStub:
                raise
              except Exception:
                pass  # Non-critical
              result["auto_categorized"] += 1
              tally_pass("mapping-rule", "explained")
      except PortStub:
        raise
      except Exception:
        # Non-critical: continue processing
        tally_pass("mapping-rule", "failed")

  # One line per batch that reached the passes (never a raw insert).
  if not opts.get("rawInsertOnly") and (result["imported"] > 0 or reread_passes > 0 or pass_hits):
    ingest_log.info(
      "ingest suggestion passes",
      rows=len(raws),
      imported=result["imported"],
      rereads=reread_passes,
      passes=pass_hits,
      **({"packagesOff": sorted(gate.off)} if gate.off else {}),
    )

  # After the last row: the matchers' finish (the collections sweep of the inbound rows), for every batch.
  matchers.finish(inbound_ids)
  return result


_INSERT_COLUMNS = re.compile(r"[a-z_]+")


def _insert_columns(payload: Mapping[str, Any]) -> dict[str, Any]:
  """The insert payload's columns, guarded to plain identifiers (they are interpolated into the statement)."""
  for key in payload:
    if not _INSERT_COLUMNS.fullmatch(key):
      raise ValueError(f"not a column: {key!r}")
  return dict(payload)


async def _update_transaction(session: AsyncSession, transaction_id: str, values: Mapping[str, Any]) -> _Refusal | None:
  """`supabase.from('transactions').update(values).eq('id', id)`; the `{ error }` it answers."""
  assignments = ", ".join(f"{k} = v.{k}" for k in _insert_columns(values))
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          f"UPDATE transactions t SET {assignments} FROM jsonb_populate_record(NULL::public.transactions, CAST(:p AS jsonb)) v WHERE t.id = CAST(:tx AS uuid)"
        ),
        {"p": js_stringify(to_js_value(dict(values))), "tx": transaction_id},
      )
  except DBAPIError as err:
    return _refusal(err)
  return None
