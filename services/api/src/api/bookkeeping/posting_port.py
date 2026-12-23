"""The posting port's event helpers (src/lib/posting, src/lib/links, src/lib/core/bookkeeping/year-end-business-events.ts).

Stubs (PLAN 4.10): bookkeeping.api.17/.18 port the posting port. Needed by ledger.delta.01's currency revaluation,
whose business-event builders call these. With POSTING_EVENTS off (the default, and the only mode Fortknox runs until
the port lands) the port hands the engine its input unchanged and never builds an event, so the revaluation posts
through the engine directly and these are reached only by a builder called on its own.

record_events_for_sql and commit_sql_posting (src/lib/posting/port.ts) are behaving stubs for banking's bulk-book and
match-batch doors: what the port does with POSTING_EVENTS off.
"""

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def link_basis_columns(basis: str) -> dict[str, Any]:
  """linkBasisColumns: the request's link basis (src/lib/links/stamp.ts)."""
  raise PortStub("src/lib/links/stamp.ts:linkBasisColumns")


def posting_evidence(link_basis: dict[str, Any]) -> dict[str, Any]:
  """postingEvidence: the event's evidence from a link basis (src/lib/core/bookkeeping/year-end-business-events.ts)."""
  raise PortStub("src/lib/core/bookkeeping/year-end-business-events.ts:postingEvidence")


def mapping_version(name: str) -> str:
  """mappingVersion: the rule version a producer's mapping runs on (src/lib/posting/mapping-version.ts)."""
  raise PortStub("src/lib/posting/mapping-version.ts:mappingVersion")


def year_end_storno_business_event(*, fiscal_period_id: str, occurred_on: str, link_basis: dict[str, Any]) -> dict[str, Any]:
  """yearEndStornoBusinessEvent (src/lib/core/bookkeeping/year-end-business-events.ts)."""
  raise PortStub("src/lib/core/bookkeeping/year-end-business-events.ts:yearEndStornoBusinessEvent")


async def record_events_for_sql(session: AsyncSession, company_id: UUID | str, *, events: Callable[[], Any]) -> dict[str, Any] | None:
  """recordEventsForSql: the events of verifikat a SQL posting function drafts and commits itself, `{ids, mode}` in the
  order the function reads their ids. Off: nothing is built or recorded, and the function is called as before."""
  return None


async def commit_sql_posting(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, *, fn: str, args: Sequence[Any]) -> Any:
  """commitSqlPosting: a SQL posting function through its engine door, with the producer's own arguments after the user.
  bulk_book_transactions and match_batch_allocate are engine.ts:commitBulkBooking and commitMatchBatchAllocation
  (bookkeeping.delta.20), whose journal_entry.committed the ports of the functions already emit."""
  if fn == "match_batch_allocate":
    from api.reconciliation import service as reconciliation

    [batch] = args
    lines = {key: batch[key] for key in ("fee_lines", "cash_lines", "debt_lines") if key in batch}
    if "business_events" in batch:
      lines |= {"event_ids": batch["business_events"]["ids"], "event_mode": batch["business_events"]["mode"]}
    return await reconciliation.match_batch_allocate(session, batch["transaction_id"], batch["allocations"], str(company_id), user_id, **lines)
  if fn != "bulk_book_transactions":
    raise PortStub("src/lib/posting/port.ts:commitSqlPosting")
  from api.transactions import bulk_book

  [given] = args
  events = given.get("business_events") or {}
  return await bulk_book.bulk_book_transactions_rpc(
    session,
    given["tx_ids"],
    given.get("existing_journal_entry_id"),
    given.get("new_entry"),
    company_id,
    user_id,
    given.get("commit_method"),
    event_ids=events.get("ids"),
    event_mode=events.get("mode"),
  )
