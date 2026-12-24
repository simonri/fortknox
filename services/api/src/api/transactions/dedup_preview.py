"""Read-only preview of the ingest dedup decision (port of src/lib/transactions/dedup-preview.ts): which rows ingest will
skip as already stored, and why, answered BEFORE anything is written.

It runs the preparation and the per-row function the commit loop runs (api.transactions.ingest), over the same rows in
the same order, so with the same stored state and options the preview and the commit agree row by row. It cannot know
what another writer stores in between, nor what the caller leaves out: the bank-file wizard asks before the settlement
account is picked, so the account guard may then never reject. Nothing is written: no inserts, no account re-enable, no
hand-mirror adoption stamps.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.shared_types import IngestSkipReason
from api.transactions.external_id import normalize_imported_description
from api.transactions.ingest import (
  build_existing_transaction_maps,
  build_ingest_dedup_state,
  decide_ingest_row,
  fetch_stored_external_ids,
  read_batch_cash_account,
  rekey_incoming_external_ids,
)


class IngestDedupPreviewOptions(TypedDict, total=False):
  """The IngestOptions that change which rows are skipped."""

  settlementAccount: str
  stableExternalIds: bool
  isNotBooked: Callable[[str], bool]


class IngestDedupPreviewRow(TypedDict):
  """What the commit will do with one row. `external_id` is the id the caller sent; the matched fields name the stored
  row that stands for it (null when not skipped)."""

  external_id: str
  would_skip: bool
  skip_reason: IngestSkipReason | None
  matched_external_id: str | None
  matched_transaction_id: str | None


async def preview_ingest_dedup(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], options: IngestDedupPreviewOptions | Mapping[str, Any] | None = None
) -> list[IngestDedupPreviewRow]:
  """previewIngestDedup: row by row, what ingest_transactions will do with `rows` under the same options, in input
  order."""
  if not rows:
    return []
  opts: Mapping[str, Any] = options or {}
  stable_external_ids = opts.get("stableExternalIds") is True
  existing_maps = await build_existing_transaction_maps(session, company_id, rows, opts.get("isNotBooked"))
  rekeyed = rekey_incoming_external_ids(rows, existing_maps, stable_external_ids)
  stored_external_ids = await fetch_stored_external_ids(session, company_id, [row["external_id"] for row in rekeyed])
  account = await read_batch_cash_account(session, company_id, opts.get("settlementAccount"))
  state = build_ingest_dedup_state(rekeyed, existing_maps, stored_external_ids, account, stable_external_ids)

  preview: list[IngestDedupPreviewRow] = []
  for sent, row in zip(rows, rekeyed, strict=True):
    skip = decide_ingest_row(state, row, normalize_imported_description(row.get("description")))
    preview.append(
      {
        "external_id": sent["external_id"],
        "would_skip": skip is not None,
        "skip_reason": skip.reason if skip else None,
        "matched_external_id": skip.matched_external_id if skip else None,
        "matched_transaction_id": skip.matched_transaction_id if skip else None,
      }
    )
  return preview


class PreviewTransaction(TypedDict, total=False):
  """The wizard's row: external_id derived EXACTLY like execute derives it (generateExternalId), and import_source the one
  execute will stamp ('camt053' / 'csv_<format>'), which the mirrors are gated on."""

  date: str
  amount: float | int | str
  description: str
  external_id: str
  currency: str | None
  import_source: str | None


class DuplicateReasons(TypedDict):
  external_id: int
  content_bridge: int


class DuplicatePreviewResult(TypedDict):
  duplicate_row_indexes: list[int]
  duplicate_count: int
  by_reason: DuplicateReasons


async def preview_duplicates(
  session: AsyncSession,
  company_id: UUID | str,
  raws: Sequence[PreviewTransaction] | Sequence[Mapping[str, Any]],
  options: IngestDedupPreviewOptions | Mapping[str, Any] | None = None,
) -> DuplicatePreviewResult:
  """previewDuplicates: indexes (ascending) of the parsed bank-file rows execute will skip, with the count per layer.
  ADVISORY while the settlement account is not known; the wizard passes it when the file's own account already is a cash
  account (crm#1204)."""
  result: DuplicatePreviewResult = {"duplicate_row_indexes": [], "duplicate_count": 0, "by_reason": {"external_id": 0, "content_bridge": 0}}
  for index, row in enumerate(await preview_ingest_dedup(session, company_id, raws, options)):
    if not row["would_skip"]:
      continue
    result["duplicate_row_indexes"].append(index)
    result["duplicate_count"] += 1
    result["by_reason"]["external_id" if row["skip_reason"] == "external_id_match" else "content_bridge"] += 1
  return result
