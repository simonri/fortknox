"""Ingest finisher: inbound rows may pay an invoice the collections provider is pursuing, so the batch's inserted inbound rows are
handed to the collection sweep (port of src/lib/collections/ingest-matcher.ts, ported ahead by banking.delta.18). It explains no
row itself, and it runs for every batch, a raw insert too."""

from typing import Any

from api.invoices.collections_sweep_hook import schedule_collection_sweep
from api.transactions.ingest_matcher import IngestBatch, IngestMatcher, IngestRow, MatchOutcome


async def _match(_batch: IngestBatch, _state: Any, _row: IngestRow) -> MatchOutcome:
  return "none"


def _finish(batch: IngestBatch, _state: Any, inbound_ids: list[str]) -> None:
  schedule_collection_sweep(batch.company_id, inbound_ids)


COLLECTIONS_SWEEP_INGEST_MATCHER = IngestMatcher(
  id="collections-sweep", order=900, module="collections", direction="income", on_reread=False, match=_match, finish=_finish
)
