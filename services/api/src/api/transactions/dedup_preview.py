"""Read-only duplicate PREVIEW for the bank-file import wizard (port of src/lib/transactions/dedup-preview.ts).

Answers "which of these parsed rows will ingest skip as duplicates?" BEFORE the user confirms the import, reusing the
execute-side machinery: Layer 1, exact `external_id` collisions against the company's stored ids; Layer 2, the
content bridge against the SAME stored-row maps ingest builds (build_existing_transaction_maps), matched with the same
(date, öre) bucketing, prefix containment, currency guard and COUNTING semantics (each stored twin is consumed once).

Deliberately advisory: no cross-channel / hand-entered mirrors (they need the batch settlement account and import
source, unknown at preview time, so the preview can only under-count), the cash-account guard runs with no batch
account (never rejects), and nothing is written. ingest's own result.duplicates remains the truth.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.external_id import content_bucket_key, descriptions_bridge, normalize_imported_description
from api.transactions.ingest import DescBucket, build_existing_transaction_maps, consume_by_external_id

_IDS = bindparam("ids", type_=ARRAY(TEXT))


class PreviewTransaction(TypedDict, total=False):
  """What the two dedup layers read: date, amount, description, external_id (derived EXACTLY like execute derives
  it, generateExternalId) and an optional currency."""

  date: str
  amount: float | int | str
  description: str
  external_id: str
  currency: str | None


class DuplicateReasons(TypedDict):
  external_id: int
  content_bridge: int


class DuplicatePreviewResult(TypedDict):
  duplicate_row_indexes: list[int]
  duplicate_count: int
  by_reason: DuplicateReasons


def _js_length(value: str) -> int:
  """String.prototype.length: UTF-16 code units."""
  return len(value.encode("utf-16-le")) // 2


async def _existing_external_ids(session: AsyncSession, company_id: UUID | str, external_ids: list[str]) -> set[str]:
  """The Layer-1 prefetch, chunked by 500 as ingestTransactions does. A refused chunk reads as no hits (the TS read
  `data` and ignored the error)."""
  found: set[str] = set()
  for i in range(0, len(external_ids), 500):
    chunk = external_ids[i : i + 500]
    try:
      async with session.begin_nested():
        rows = await session.execute(
          text("SELECT external_id FROM transactions WHERE company_id = :c AND external_id = ANY(:ids)").bindparams(_IDS), {"c": company_id, "ids": chunk}
        )
        found.update(r[0] for r in rows)
    except DBAPIError:
      continue
  return found


async def preview_duplicates(session: AsyncSession, company_id: UUID | str, raws: Sequence[Mapping[str, Any]]) -> DuplicatePreviewResult:
  """previewDuplicates: indexes (ascending) of the parsed rows ingest would skip, with the count per layer."""
  result: DuplicatePreviewResult = {"duplicate_row_indexes": [], "duplicate_count": 0, "by_reason": {"external_id": 0, "content_bridge": 0}}
  if not raws:
    return result

  # The same stored-row universe execute-side ingest dedups against.
  existing_maps = await build_existing_transaction_maps(session, company_id, raws)
  existing_external_ids = await _existing_external_ids(session, company_id, [t["external_id"] for t in raws])
  # Reserve every stored row an incoming id names before the loop, as ingest does.
  for raw in raws:
    if raw["external_id"] in existing_external_ids:
      consume_by_external_id(existing_maps, raw["external_id"])

  def flag(index: int, reason: Literal["external_id", "content_bridge"]) -> None:
    result["duplicate_row_indexes"].append(index)
    result["duplicate_count"] += 1
    result["by_reason"][reason] += 1

  for index, raw in enumerate(raws):
    # Layer 1: exact id collision, identical to ingest's first check.
    if raw["external_id"] in existing_external_ids:
      flag(index, "external_id")
      continue

    # Layer 2: text bridge with counting semantics. Booked map first, then unbooked imports, mirroring ingest's
    # consume order. The LONGEST bridging description wins, so a more specific twin is consumed before a generic one.
    description = normalize_imported_description(raw["description"])
    bucket_key = content_bucket_key(raw["date"], raw["amount"])
    raw_currency = raw.get("currency")

    def consume_text_bridge_twin(bucket: DescBucket, description: str = description, bucket_key: str = bucket_key, raw_currency: Any = raw_currency) -> bool:
      entries = bucket.get(bucket_key)
      if not entries:
        return False
      best_idx = -1
      best_len = -1
      for i, entry in enumerate(entries):
        # Currency guard, null-tolerant as ingest: the bucket key carries no currency, so a known mismatch means two
        # different movements.
        same_currency = entry["currency"] is None or raw_currency is None or entry["currency"] == raw_currency
        if not same_currency:
          continue
        length = _js_length(entry["desc"])
        if descriptions_bridge(description, entry["desc"]) and length > best_len:
          best_idx = i
          best_len = length
      if best_idx == -1:
        return False
      entries.pop(best_idx)
      return True

    if consume_text_bridge_twin(existing_maps.booked) or consume_text_bridge_twin(existing_maps.unbooked_imported):
      flag(index, "content_bridge")

  return result
