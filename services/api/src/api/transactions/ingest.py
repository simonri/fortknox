"""The generic transaction ingestion pipeline (port of src/lib/transactions/ingest.ts; the stored-row content-dedup maps
`build_existing_transaction_maps` and `consume_by_external_id` were ported early by banking.api.07 for the read-only
bank-import duplicate preview, api.transactions.dedup_preview, ingest_transactions and the rest by banking.api.08).

ingest_transactions handles, for bank file import and Enable Banking PSD2 sync alike:
1. dedup via external_id (Layer 1, with the stable ids re-keyed against the stored rows first);
1b/1c. content dedup (date + öre + bridging description, the cross-channel mirror and the booked-hand-entered mirror)
   against booked rows of any source and unbooked import-feed rows (Layer 2), with the account and currency guards;
2. the insert (or the checked insert_bank_transaction boundary for a bank route), with the SEK conversion;
3. invoice, supplier-invoice and ROT/RUT payout suggestions;
4. mapping-rule auto-categorization, development and testing only.
Two shadow-only measurements (same-feed scope drift, ±1-day date drift) log and count without changing what is
inserted.

Collaborators are called through their modules (invoices_service.get_best_invoice_match, riksbanken.fetch_exchange_rate,
...), looked up at call time, so the owner stubs and the tests' seams resolve to whatever the module holds then.
"""

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, NotRequired, TypedDict, cast
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import counterparty_templates, mapping_engine, transaction_entries
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.common.js_error import database_error_fields, error_message
from api.common.js_json import js_stringify, to_js_value
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.shared_types import IngestOptions, IngestResult, RawTransaction
from api.common.zod import js_trim
from api.companies import entity_type as entity_type_module
from api.currency import riksbanken
from api.invoices import service as invoices_service
from api.money import from_double, js_round2, to_double
from api.settings import Environment, settings
from api.transactions import transaction_method
from api.transactions.external_id import content_bucket_key, descriptions_bridge, normalize_imported_description, reconcile_stable_external_ids, shift_iso_date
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


_STORED_COLUMNS = "id, date, amount, original_description, description, cash_account_id, import_source, bank_connection_id, currency, external_id"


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
      is_not_booked is not None and is_not_booked(original_text) is True,
    )
    if tx["external_id"]:
      by_external_id[tx["external_id"]] = key


async def build_existing_transaction_maps(
  session: AsyncSession,
  company_id: UUID | str,
  raw_transactions: Sequence[Mapping[str, Any]],
  is_not_booked: Callable[[str], bool] | None = None,
) -> ExistingTransactionMaps:
  """buildExistingTransactionMaps: the (date, öre)-bucketed maps of the company's already-stored transactions in the
  batch's date range, the stored-row universe every content-dedup layer works against. A refused map query leaves
  that map empty (non-critical: that dedup layer is skipped). `is_not_booked` (IngestOptions.isNotBooked) marks the stored
  rows the batch's feed reads as not booked, by their bank text."""
  maps = ExistingTransactionMaps()
  if not raw_transactions:
    return maps
  dates = sorted(t["date"] for t in raw_transactions)
  params = {"c": company_id, "f": dates[0], "t": dates[-1]}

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

# The date-drift shadow's window (±1 day, the only gap observed).
DATE_DRIFT_WINDOW_DAYS = 1

_RATE_FETCH_CONCURRENCY = 4

_ISO_DATE = js_re(r"^\d{4}-\d{2}-\d{2}$")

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


def _amount(value: Any) -> Decimal:
  """The amount as Postgres receives it over PostgREST: a JS number's shortest digits."""
  if isinstance(value, Decimal):
    return value
  if isinstance(value, float):
    return from_double(value)
  return Decimal(value)


def _is_positive(value: Any) -> bool:
  return value is not None and _amount(value) > 0


def _is_negative(value: Any) -> bool:
  return value is not None and _amount(value) < 0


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


def _shadow_enabled(name: str) -> bool:
  """`process.env.<name> !== 'off'`, read as FORTKNOX_<name> (default on)."""
  return os.environ.get(f"FORTKNOX_{name}") != "off"


def _auto_book_enabled() -> bool:
  """`NODE_ENV === 'development' || NODE_ENV === 'test'`: auto-booking never runs on the deployed app."""
  return settings.ENV in (Environment.development, Environment.testing)


async def _existing_external_ids(session: AsyncSession, company_id: UUID | str, external_ids: list[Any]) -> set[str]:
  """The batch's ids already stored for the company, read in chunks of 500. A refused chunk reads as none stored
  (the TS's `data?.forEach`)."""
  existing: set[str] = set()
  for i in range(0, len(external_ids), 500):
    chunk = [e for e in external_ids[i : i + 500] if e is not None]
    if not chunk:
      continue
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(
            text("SELECT external_id FROM transactions WHERE company_id = :c AND external_id = ANY(CAST(:ids AS text[]))"),
            {"c": company_id, "ids": chunk},
          )
        ).all()
    except DBAPIError:
      continue
    existing.update(r.external_id for r in rows)
  return existing


async def _unpaid_supplier_invoices(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """`supplier_invoices` `*, supplier:suppliers(*)`, registered or approved with remaining_amount > 0; [] when the
  read is refused (non-critical: supplier-invoice matching is skipped)."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            """SELECT si.*, to_jsonb(s) AS supplier FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
                WHERE si.company_id = :c AND si.status IN ('registered', 'approved') AND si.remaining_amount > 0"""
          ),
          {"c": company_id},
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


def _bucket_count(counts: dict[str, int], key: str) -> None:
  counts[key] = counts.get(key, 0) + 1


async def ingest_transactions(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  raw_transactions: Sequence[RawTransaction] | Sequence[Mapping[str, Any]],
  options: IngestOptions | Mapping[str, Any] | None = None,
) -> IngestResult:
  """ingestTransactions: dedupe, insert, suggest matches and (development/testing only) auto-categorize a batch of
  raw transactions; the IngestResult totals. Raises for a bank route that does not match the batch, a cash-account
  read or route check that fails on the bank route, a refused re-enable of the settlement account, and a refused bank
  adoption. A refused insert is counted in `errors` (the first one in `first_error`); an external_id another writer
  stored mid-batch counts as a duplicate."""
  opts: Mapping[str, Any] = options or {}
  raws: list[dict[str, Any]] = [dict(r) for r in raw_transactions]
  route = opts.get("bankRoute")
  if route:
    if opts.get("settlementAccount") != route["ledgerAccount"] or any(
      raw.get("bank_connection_id") != route["connectionId"] or (raw.get("currency").upper() if raw.get("currency") is not None else None) != route["currency"]
      for raw in raws
    ):
      raise RuntimeError("Bank ingest context does not match the fetched batch")
  result: IngestResult = {
    "imported": 0,
    "duplicates": 0,
    "reconciled": 0,
    "auto_categorized": 0,
    "auto_matched_invoices": 0,
    "errors": 0,
    "transaction_ids": [],
    "shadow_scope_drift_candidates": 0,
    "shadow_date_drift_candidates": 0,
  }
  ingest_log = log.bind(companyId=str(company_id))
  # SHADOW-ONLY instrumentation (never changes what is inserted): the same-feed scope-drift bridge and the date-drift
  # bridge. Default on; FORTKNOX_DEDUP_SCOPE_DRIFT_MODE / FORTKNOX_DEDUP_DATE_DRIFT_MODE = off silence them.
  scope_drift_shadow = _shadow_enabled("DEDUP_SCOPE_DRIFT_MODE")
  date_drift_shadow = _shadow_enabled("DEDUP_DATE_DRIFT_MODE")

  existing_maps = await build_existing_transaction_maps(session, company_id, raws, opts.get("isNotBooked"))

  # Stable (date, öre, index) ids name a transaction only while its bucket's set of rows never changes: re-key them
  # against the stored rows before any dedup layer runs.
  stored_entries = [entry for bucket in (existing_maps.booked, existing_maps.unbooked_imported) for entries in bucket.values() for entry in entries]
  reconciled_ids = reconcile_stable_external_ids(
    [{"external_id": raw.get("external_id"), "description": normalize_imported_description(raw.get("description"))} for raw in raws],
    stored_entries,
  )
  raws = [raw if reconciled_ids[i] == raw.get("external_id") else {**raw, "external_id": reconciled_ids[i]} for i, raw in enumerate(raws)]

  # Every row in one ingest call shares an import_source, so the first row's source identifies the batch's channel
  # (the cross-channel mirror: equal incoming and other-feed stored counts in a (date, öre) bucket).
  batch_source = raws[0].get("import_source") if raws else None
  batch_is_import_feed = is_imported_transaction({"import_source": batch_source})
  incoming_by_bucket: dict[str, int] = {}
  cross_source_stored_by_bucket: dict[str, int] = {}
  incoming_currency_by_bucket: dict[str, Any] = {}
  if batch_is_import_feed:
    for raw in raws:
      k = content_bucket_key(raw["date"], raw["amount"])
      _bucket_count(incoming_by_bucket, k)
      cur = raw.get("currency")
      if k not in incoming_currency_by_bucket:
        incoming_currency_by_bucket[k] = cur
      elif incoming_currency_by_bucket[k] != cur:
        incoming_currency_by_bucket[k] = _MIXED_CURRENCIES
    for bucket in (existing_maps.booked, existing_maps.unbooked_imported):
      for k, entries in bucket.items():
        for entry in entries:
          # A row the feed reads as not booked is no mirror twin.
          if entry["isImportFeed"] and entry["source"] != batch_source and not entry.get("notBooked"):
            _bucket_count(cross_source_stored_by_bucket, k)

  # rawInsertOnly (viewer imports) skips the supplier-invoice and ROT/RUT pools and the exchange rates.
  unpaid_supplier_invoices: list[dict[str, Any]] = []
  open_rot_rut_payout_requests: list[dict[str, Any]] = []
  exchange_rates_by_date: dict[str, dict[str, Any]] = {}
  if not opts.get("rawInsertOnly"):
    unpaid_supplier_invoices = await _unpaid_supplier_invoices(session, company_id)
    open_rot_rut_payout_requests = list(await invoices_service.load_open_rot_rut_payout_requests(session, company_id))
    exchange_rates_by_date = await _exchange_rates_by_date(session, raws)

  # Layer 1 pre-fetch. A stored row an incoming id names is accounted for by Layer 1: take it out of the content
  # buckets BEFORE the loop, so counting semantics hold across both layers, independent of batch order.
  external_ids = [raw.get("external_id") for raw in raws]
  existing_external_ids = await _existing_external_ids(session, company_id, external_ids)
  for raw in raws:
    if raw.get("external_id") in existing_external_ids:
      consume_by_external_id(existing_maps, raw["external_id"])

  # The cash account this batch settled on (cash_accounts.ledger_account is unique per company), and every row's
  # physical key (IBAN + currency) for the account guard. A miss leaves the rows unbound; nothing is created here.
  cash_account_id: str | None = None
  physical_key_by_id: dict[str, str] = {}
  settlement_account = opts.get("settlementAccount")
  if settlement_account:
    cash_rows, cash_error = await _cash_account_rows(session, company_id)
    if cash_error is not None and route:
      raise RuntimeError(f"Bank ingest account read failed: {_refusal(cash_error)['message']}")
    bound_row: dict[str, Any] | None = None
    for row in cash_rows:
      if row["ledger_account"] == settlement_account:
        cash_account_id = row["id"]
        bound_row = row
      key = cash_accounts_service.physical_account_key(row)
      if key:
        physical_key_by_id[row["id"]] = key
    # An account the company turned off as unused comes back on before rows land on it (no-op for an enabled account
    # and one a bank connection holds; refuses a disabled invoice payee).
    if route:
      if cash_account_id != route["cashAccountId"]:
        raise RuntimeError("Bank ingest account changed; reload the route")
    elif bound_row is not None:
      await cash_accounts_service.reenable_if_unused(session, company_id, bound_row)

  def same_account(entry_account: str | None) -> bool:
    return cash_accounts_service.same_cash_account(cash_account_id, entry_account, physical_key_by_id)

  # Incoming rows Layer 1 will NOT reconcile, per bucket: the honest count of rows reaching the content layer (the
  # hand-entered mirror and the scope-drift shadow compare against it).
  incoming_id_set = set(external_ids)
  unmatched_incoming_by_bucket: dict[str, int] = {}
  if batch_is_import_feed:
    for raw in raws:
      if raw.get("external_id") not in existing_external_ids:
        _bucket_count(unmatched_incoming_by_bucket, content_bucket_key(raw["date"], raw["amount"]))

  # Booked-hand-entered mirror candidates, counted with the SAME guards the consume step applies (account
  # compatibility + currency), so an unconsumable twin can never switch the mirror on.
  booked_hand_entered_by_bucket: dict[str, int] = {}
  if batch_is_import_feed:
    for k, entries in existing_maps.booked.items():
      # No incoming rows in this bucket, or they disagree on currency: the currency gate cannot be evaluated
      # per-bucket, so the hand-entered mirror stays off there (conservative: the row inserts).
      if k not in incoming_currency_by_bucket or incoming_currency_by_bucket[k] is _MIXED_CURRENCIES:
        continue
      bucket_currency = incoming_currency_by_bucket[k]
      for entry in entries:
        if entry["isImportFeed"]:
          continue
        if not same_account(entry["cashAccountId"]):
          continue
        if entry["currency"] is not None and bucket_currency is not None and entry["currency"] != bucket_currency:
          continue
        _bucket_count(booked_hand_entered_by_bucket, k)

  drift_candidate_stored_by_bucket: dict[str, int] = {}
  if batch_is_import_feed and scope_drift_shadow:
    account_incompatible_drift_rows = 0
    for bucket in (existing_maps.booked, existing_maps.unbooked_imported):
      for k, entries in bucket.items():
        for entry in entries:
          same_feed = entry["isImportFeed"] and entry["source"] == batch_source
          account_compatible = same_account(entry["cashAccountId"])
          id_orphaned = entry["externalId"] is not None and entry["externalId"] not in incoming_id_set
          if same_feed and account_compatible and id_orphaned:
            _bucket_count(drift_candidate_stored_by_bucket, k)
          elif same_feed and id_orphaned:
            account_incompatible_drift_rows += 1
    if account_incompatible_drift_rows > 0:
      ingest_log.info(
        "import dedup shadow: account-incompatible same-feed orphaned ids",
        decision="same-feed-scope-drift-cross-account",
        mode="shadow",
        count=account_incompatible_drift_rows,
        cashAccountId=cash_account_id,
        batchSource=batch_source,
      )

  # Date-drift snapshot: a COPY of each stored bucket, taken before Layer 2's splices.
  stored_by_bucket_for_drift: dict[str, list[BucketEntry]] = {}
  if batch_is_import_feed and date_drift_shadow:
    for bucket in (existing_maps.booked, existing_maps.unbooked_imported):
      for k, entries in bucket.items():
        stored_by_bucket_for_drift.setdefault(k, []).extend(entries)

  # Invoices already suggested within this batch, so one invoice is never suggested for two transactions.
  matched_invoice_ids: set[str] = set()
  matched_supplier_invoice_ids: set[str] = set()
  matched_rot_rut_request_ids: set[str] = set()

  for raw in raws:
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

    # 1. Layer 1: external_id (batch pre-fetched).
    if raw.get("external_id") in existing_external_ids:
      result["duplicates"] += 1
      continue

    # 1b/1c. Layer 2: the content-dedup bridge against booked rows (any source), then unbooked import-feed rows: a
    # bridging description (longest first), else the cross-channel mirror, else the booked-hand-entered mirror, all
    # behind the account and currency guards, consumed with COUNTING semantics.
    bucket_key = content_bucket_key(raw["date"], raw["amount"])
    raw_currency = raw.get("currency")
    cross_count = cross_source_stored_by_bucket.get(bucket_key, 0)
    cross_source_mirror = batch_is_import_feed and cross_count > 0 and incoming_by_bucket.get(bucket_key) == cross_count
    hand_count = booked_hand_entered_by_bucket.get(bucket_key, 0)
    hand_entered_mirror = batch_is_import_feed and hand_count > 0 and unmatched_incoming_by_bucket.get(bucket_key) == hand_count

    def consume_bridging_twin(bucket: DescBucket) -> BucketEntry | None:
      entries = bucket.get(bucket_key)  # noqa: B023
      if not entries:
        return None
      best_idx = -1
      best_len = -1
      cross_idx = -1
      hand_idx = -1
      for i, entry in enumerate(entries):
        if not same_account(entry["cashAccountId"]):
          continue
        # Currency guard, shared by all three match paths: the bucket key carries no currency.
        if not (entry["currency"] is None or raw_currency is None or entry["currency"] == raw_currency):  # noqa: B023
          continue
        if descriptions_bridge(description, entry["desc"]) and _js_len(entry["desc"]) > best_len:  # noqa: B023
          best_idx = i
          best_len = _js_len(entry["desc"])
        if cross_idx == -1 and cross_source_mirror and entry["isImportFeed"] and entry["source"] != batch_source and not entry.get("notBooked"):  # noqa: B023
          cross_idx = i
        if hand_idx == -1 and hand_entered_mirror and not entry["isImportFeed"]:  # noqa: B023
          hand_idx = i
      idx = best_idx if best_idx != -1 else cross_idx if cross_idx != -1 else hand_idx
      if idx == -1:
        return None
      return entries.pop(idx)

    consumed_twin = consume_bridging_twin(existing_maps.booked) or consume_bridging_twin(existing_maps.unbooked_imported)
    if consumed_twin:
      result["duplicates"] += 1
      # The only per-row record of WHICH affärshändelse this judgement call dropped, and against what.
      ingest_log.info(
        "import dedup: content-bridge duplicate skipped",
        decision="content-bridge",
        mode="enforced",
        bucket=bucket_key,
        incomingExternalId=raw.get("external_id"),
        incomingDescription=description,
        incomingAmount=raw["amount"],
        incomingCurrency=raw_currency,
        incomingSource=raw.get("import_source"),
        cashAccountId=cash_account_id,
        matchedStoredId=consumed_twin["id"],
        matchedStoredExternalId=consumed_twin["externalId"],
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
              from api.open_banking import ingest_route as bank_ingest_route  # the route module imports the cash-account stack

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

    # SHADOW-ONLY: same-feed scope drift. This row survived Layers 1 and 2 and WILL insert; record it when its bucket
    # is a symmetric same-feed drift mirror. No effect on imported/duplicates.
    if scope_drift_shadow and batch_is_import_feed:
      drift_count = drift_candidate_stored_by_bucket.get(bucket_key, 0)
      unmatched_count = unmatched_incoming_by_bucket.get(bucket_key, 0)
      if drift_count > 0 and unmatched_count == drift_count:
        matched: BucketEntry | None = None
        for bucket in (existing_maps.booked, existing_maps.unbooked_imported):
          bucket_entries = bucket.get(bucket_key)
          if not bucket_entries:
            continue
          matched = next(
            (
              e
              for e in bucket_entries
              if e["isImportFeed"]
              and e["source"] == batch_source
              and e["externalId"] is not None
              and e["externalId"] not in incoming_id_set
              and same_account(e["cashAccountId"])
            ),
            None,
          )
          if matched:
            break
        if matched:
          result["shadow_scope_drift_candidates"] = result.get("shadow_scope_drift_candidates", 0) + 1
          ingest_log.info(
            "import dedup shadow: same-feed scope-drift candidate",
            decision="same-feed-scope-drift",
            mode="shadow",
            bucket=bucket_key,
            unmatchedIncoming=unmatched_count,
            driftCandidates=drift_count,
            incomingExternalId=raw.get("external_id"),
            incomingDescription=description,
            incomingAmount=raw["amount"],
            incomingSource=raw.get("import_source"),
            cashAccountId=cash_account_id,
            matchedStoredExternalId=matched["externalId"],
            matchedStoredDescription=matched["desc"],
            matchedStoredCashAccountId=matched["cashAccountId"],
          )

    # SHADOW-ONLY: date drift. Look ±1 day for an account-compatible stored twin that bridges by description or is a
    # cross-feed count-symmetric mirror displaced by a day. A malformed date skips detection (fail-safe).
    if date_drift_shadow and batch_is_import_feed and isinstance(raw["date"], str) and _ISO_DATE.search(raw["date"]):
      drift_match: tuple[BucketEntry, int, str] | None = None
      incoming_here = incoming_by_bucket.get(bucket_key, 0)
      delta = 1
      while delta <= DATE_DRIFT_WINDOW_DAYS and not drift_match:
        for sign in (-1, 1):
          adj_key = content_bucket_key(shift_iso_date(raw["date"], sign * delta), raw["amount"])
          adj_entries = stored_by_bucket_for_drift.get(adj_key)
          if not adj_entries:
            continue
          adj_cross_feed = len([e for e in adj_entries if e["isImportFeed"] and e["source"] != batch_source and same_account(e["cashAccountId"])])
          mirror_symmetric = adj_cross_feed > 0 and incoming_here == adj_cross_feed
          for entry in adj_entries:
            if not same_account(entry["cashAccountId"]):
              continue
            if descriptions_bridge(description, entry["desc"]):
              drift_match = (entry, sign * delta, "desc")
              break
            if mirror_symmetric and entry["isImportFeed"] and entry["source"] != batch_source:
              drift_match = (entry, sign * delta, "cross-channel")
              break
          if drift_match:
            break
        delta += 1
      if drift_match:
        result["shadow_date_drift_candidates"] = result.get("shadow_date_drift_candidates", 0) + 1
        ingest_log.info(
          "import dedup shadow: date-drift candidate",
          decision="date-drift",
          mode="shadow",
          signal=drift_match[2],
          dayGap=drift_match[1],
          bucket=bucket_key,
          incomingExternalId=raw.get("external_id"),
          incomingDescription=description,
          incomingAmount=raw["amount"],
          incomingSource=raw.get("import_source"),
          cashAccountId=cash_account_id,
          matchedStoredExternalId=drift_match[0]["externalId"],
          matchedStoredDescription=drift_match[0]["desc"],
          matchedStoredCashAccountId=drift_match[0]["cashAccountId"],
        )

    # 2. Insert (with the SEK conversion for foreign currencies).
    rate_info = exchange_rates_by_date.get(f"{raw.get('currency')}|{raw['date']}") if raw.get("currency") and raw.get("currency") != "SEK" else None
    amount_sek = js_round2(to_double(_amount(raw["amount"])) * to_double(rate_info["rate"])) if rate_info else None
    insert_payload: dict[str, Any] = {
      "company_id": str(company_id),
      "user_id": str(user_id),
      "bank_connection_id": _or_null(raw.get("bank_connection_id")),
      "cash_account_id": cash_account_id,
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
      "exchange_rate": rate_info["rate"] if rate_info and rate_info.get("rate") is not None else None,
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
    }
    # supabase-js drops undefined keys, so PostgREST left those columns to their defaults (currency 'SEK').
    for key in ("external_id", "currency"):
      if key not in raw:
        del insert_payload[key]
    new_transaction: dict[str, Any] | None = None
    insert_error: _Refusal | None = None
    try:
      async with session.begin_nested():
        if route:
          from api.open_banking import ingest_route as bank_ingest_route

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
        result["duplicates"] += 1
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

    if opts.get("rawInsertOnly"):
      continue

    # Reconciliation against existing GL lines is intentionally NOT run on import (a manual operation now).

    # 3. Income: invoice matching (OCR/reference first, inside get_best_invoice_match).
    if _is_positive(new_transaction.get("amount")):
      try:
        async with session.begin_nested():
          best_match = await invoices_service.get_best_invoice_match(session, company_id, new_transaction, 0.50)
          if best_match and best_match["invoice"]["id"] not in matched_invoice_ids:
            await _update_ignoring_error(session, new_transaction["id"], {"potential_invoice_id": best_match["invoice"]["id"]})
            await invoices_service.log_match_event(
              session,
              user_id,
              new_transaction["id"],
              "auto_suggested",
              {"invoiceId": best_match["invoice"]["id"], "matchConfidence": best_match.get("confidence"), "matchMethod": best_match.get("matchReason")},
            )
            matched_invoice_ids.add(best_match["invoice"]["id"])
            result["auto_matched_invoices"] += 1
            # Skip the mapping engine: an auto-categorized verifikat would conflict with the invoice payment entry.
            continue
      except PortStub:
        raise
      except Exception:
        pass  # Non-critical: continue processing

    # 3b. Expense: supplier invoice matching, ALWAYS a suggestion (potential_supplier_invoice_id), never a hard link.
    if _is_negative(new_transaction.get("amount")) and unpaid_supplier_invoices:
      try:
        async with session.begin_nested():
          match = invoices_service.find_supplier_invoice_match(new_transaction, unpaid_supplier_invoices)
          if match and match["supplierInvoice"]["id"] not in matched_supplier_invoice_ids:
            await _update_ignoring_error(session, new_transaction["id"], {"potential_supplier_invoice_id": match["supplierInvoice"]["id"]})
            await invoices_service.log_match_event(
              session,
              user_id,
              new_transaction["id"],
              "auto_suggested",
              {"supplierInvoiceId": match["supplierInvoice"]["id"], "matchConfidence": match.get("confidence"), "matchMethod": match.get("matchMethod")},
            )
            if match["confidence"] >= 0.85 and not match.get("ambiguous"):
              # High-confidence unambiguous hit: drain the pool, skip the mapping engine.
              unpaid_supplier_invoices = [inv for inv in unpaid_supplier_invoices if inv["id"] != match["supplierInvoice"]["id"]]
              matched_supplier_invoice_ids.add(match["supplierInvoice"]["id"])
              result["auto_matched_invoices"] += 1
              continue
            # Lower confidence (0.70-0.85) or ambiguous: tentative, the pool is not drained.
      except PortStub:
        raise
      except Exception:
        pass  # Non-critical: continue processing

    # 3c. Income without an invoice hint: ROT/RUT payout matching (Skatteverket's lump sum for an open begäran),
    # always a suggestion (potential_rot_rut_payout_request_id).
    if _is_positive(new_transaction.get("amount")) and open_rot_rut_payout_requests:
      try:
        async with session.begin_nested():
          rot_match = invoices_service.find_rot_rut_payout_match(new_transaction, open_rot_rut_payout_requests)
          if rot_match and rot_match["request"]["id"] not in matched_rot_rut_request_ids:
            # A hint that never persisted must not drain the pool or count as a match.
            await session.execute(
              text("UPDATE transactions SET potential_rot_rut_payout_request_id = :r WHERE id = :id"),
              {"r": rot_match["request"]["id"], "id": new_transaction["id"]},
            )
            await invoices_service.log_match_event(
              session,
              user_id,
              new_transaction["id"],
              "auto_suggested",
              {
                "matchConfidence": rot_match.get("confidence"),
                "matchMethod": rot_match.get("matchMethod"),
                "newState": {"rot_rut_payout_request_id": rot_match["request"]["id"]},
              },
            )
            matched_rot_rut_request_ids.add(rot_match["request"]["id"])
            open_rot_rut_payout_requests = [req for req in open_rot_rut_payout_requests if req["id"] != rot_match["request"]["id"]]
            result["auto_matched_invoices"] += 1
            continue
          # 3d. No single begäran equals the row: Skatteverket bundles the beslut it pays that day into one transfer,
          # so try the exact covering set (#2239). A set has no hint column, but the row still skips the mapping
          # engine and drains the pool.
          if not rot_match:
            payout_set = invoices_service.find_rot_rut_payout_set_match(new_transaction, open_rot_rut_payout_requests)
            if payout_set and len(payout_set["requests"]) > 1:
              request_ids = [req["id"] for req in payout_set["requests"]]
              await invoices_service.log_match_event(
                session,
                user_id,
                new_transaction["id"],
                "auto_suggested",
                {
                  "matchConfidence": payout_set.get("confidence"),
                  "matchMethod": payout_set.get("matchMethod"),
                  "newState": {"rot_rut_payout_request_ids": request_ids},
                },
              )
              matched_rot_rut_request_ids.update(request_ids)
              open_rot_rut_payout_requests = [req for req in open_rot_rut_payout_requests if req["id"] not in request_ids]
              result["auto_matched_invoices"] += 1
              continue
      except PortStub:
        raise
      except Exception:
        pass  # Non-critical: continue processing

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
            settlement_account,
          )
          if mapping_result["confidence"] >= 0.8 and not mapping_result.get("requires_review"):
            journal_entry = await transaction_entries.create_transaction_journal_entry(session, company_id, user_id, new_transaction, mapping_result)
            if journal_entry:
              await _update_ignoring_error(
                session, new_transaction["id"], {"journal_entry_id": journal_entry["id"], "is_business": not mapping_result.get("default_private")}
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
      except PortStub:
        raise
      except Exception:
        pass  # Non-critical: continue processing

  return result


_INSERT_COLUMNS = re.compile(r"[a-z_]+")


def _insert_columns(payload: Mapping[str, Any]) -> dict[str, Any]:
  """The insert payload's columns, guarded to plain identifiers (they are interpolated into the statement)."""
  for key in payload:
    if not _INSERT_COLUMNS.fullmatch(key):
      raise ValueError(f"not a column: {key!r}")
  return dict(payload)


async def _update_ignoring_error(session: AsyncSession, transaction_id: str, values: Mapping[str, Any]) -> None:
  """`await supabase.from('transactions').update(values).eq('id', id)` whose `{ error }` the TS never read: a refused
  update is swallowed and processing continues."""
  assignments = ", ".join(f"{k} = v.{k}" for k in _insert_columns(values))
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          f"UPDATE transactions t SET {assignments} FROM jsonb_populate_record(NULL::public.transactions, CAST(:p AS jsonb)) v WHERE t.id = CAST(:tx AS uuid)"
        ),
        {"p": js_stringify(to_js_value(dict(values))), "tx": transaction_id},
      )
  except DBAPIError:
    pass
