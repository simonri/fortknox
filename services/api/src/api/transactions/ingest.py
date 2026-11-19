"""The transaction ingestion pipeline (port of src/lib/transactions/ingest.ts, in part: the stored-row content-dedup
maps `build_existing_transaction_maps` and `consume_by_external_id`, ported early by banking.api.07 for the read-only
bank-import duplicate preview, api.transactions.dedup_preview). ingestTransactions and the rest of the file land with
banking.api.08 (api.transactions.service.ingest_transactions is its stub until then)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.transactions.external_id import content_bucket_key, normalize_imported_description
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


def _fill(bucket: DescBucket, by_external_id: dict[str, str], rows: list[dict[str, Any]]) -> None:
  for tx in rows:
    # Key off the immutable bank original, not the user-editable description: a title edit must never make the dedup
    # bridge miss a genuine re-import.
    original = tx["original_description"] if tx["original_description"] is not None else tx["description"]
    tx_date = tx["date"].isoformat() if isinstance(tx["date"], date) else tx["date"]
    key = _add_to_bucket(
      bucket,
      _text(tx["id"]),
      tx_date,
      tx["amount"],
      normalize_imported_description(original),
      _text(tx["cash_account_id"]),
      tx["import_source"],
      is_imported_transaction({"import_source": tx["import_source"], "bank_connection_id": tx["bank_connection_id"]}),
      tx["currency"],
      tx["external_id"],
    )
    if tx["external_id"]:
      by_external_id[tx["external_id"]] = key


async def build_existing_transaction_maps(
  session: AsyncSession, company_id: UUID | str, raw_transactions: Sequence[Mapping[str, Any]]
) -> ExistingTransactionMaps:
  """buildExistingTransactionMaps: the (date, öre)-bucketed maps of the company's already-stored transactions in the
  batch's date range, the stored-row universe every content-dedup layer works against. A refused map query leaves
  that map empty (non-critical: that dedup layer is skipped)."""
  maps = ExistingTransactionMaps()
  if not raw_transactions:
    return maps
  dates = sorted(t["date"] for t in raw_transactions)
  params = {"c": company_id, "f": dates[0], "t": dates[-1]}

  booked = await _stored_rows(session, "journal_entry_id IS NOT NULL", params)
  if booked is not None:
    _fill(maps.booked, maps.bucket_key_by_external_id, booked)

  # ALL unbooked import-feed rows, not just enable_banking: feeds always set a non-null import_source outside the
  # user-created allowlist (manual/mcp); null / manual / mcp are hand-entered and intentionally excluded.
  unbooked = await _stored_rows(
    session, "journal_entry_id IS NULL AND import_source IS NOT NULL AND import_source <> 'manual' AND import_source <> 'mcp'", params
  )
  if unbooked is not None:
    _fill(maps.unbooked_imported, maps.bucket_key_by_external_id, unbooked)
  return maps
