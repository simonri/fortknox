"""Periodic reconciliation of inbox items stranded on booked transactions (port of
src/lib/transactions/inbox-underlag-reconcile.ts, #1548).

An item whose matched transaction is booked should have its document anchored to that verifikat (BFL 5 kap 6-7 §)
and carry the created_journal_entry_id stamp. What leaves an item behind:
- transient: the link failed at propagation time; re-running the propagation links it.
- locked: the verifikat sits in a closed or locked period (enforce_period_lock_documents); counted, not retried.
- permanent: the item's document is anchored to a DIFFERENT verifikat; never stolen, counted and logged.

The scan reads every matched, unconsumed item and bounds the WORK: at most `max_items` unlinked items are linked per
run. Transactions whose items already read anchored are still propagated, outside the budget (the pinned document and
the stamp only the propagation covers; that leg shrinks its own population). The one implementation the daily cron
(purchasing's underlag-reconcile actor) and the backfill script share. It never raises: a failing company is counted
and the run continues. A run that changed the underlag-to-verifikat linkage appends one 'InboxUnderlagReconciled'
behandlingshistorik event per repaired transaction (BFNAR 2013:2 kap 8).

The candidate scan is cross-company by design (a cron reads every tenant); it is one direct query, where the TS paged
it 1000 rows at a time past PostgREST's cap.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit import processing_history
from api.common.js_error import error_message
from api.common.port_stub import PortStub
from api.transactions import inbox_underlag
from api.transactions.inbox_underlag import UnderlagAnchoringResult

# Registered in processing_event_types by migration 20260828154800.
INBOX_UNDERLAG_RECONCILED_EVENT = "InboxUnderlagReconciled"

# Default actor id in behandlingshistorik when the caller names none.
DEFAULT_RECONCILE_ACTOR_ID = "inbox-underlag-reconcile"

# Link budget per run (unlinked items linked) so a scheduled pass stays bounded.
DEFAULT_RECONCILE_MAX_ITEMS = 1000


class ReconcileStrandedInboxUnderlagSummary(TypedDict):
  execute: bool
  scanned: int
  truncated: bool
  strandedOnBooked: int
  repaired: int
  alreadyAnchored: int
  stillUnlinked: int
  unlinkedLocked: int
  deferred: int
  anchoredElsewhere: int
  companiesTouched: int
  historyAppended: int
  failures: int
  # Scanned items in companies archived by a migration reset, left alone: their rows are immutable by trigger.
  skippedResetArchives: int


class _StrandedItem(TypedDict):
  id: str
  company_id: str
  matched_transaction_id: str
  document_id: str | None


def _empty_summary(execute: bool) -> ReconcileStrandedInboxUnderlagSummary:
  return {
    "execute": execute,
    "scanned": 0,
    "truncated": False,
    "strandedOnBooked": 0,
    "repaired": 0,
    "alreadyAnchored": 0,
    "stillUnlinked": 0,
    "unlinkedLocked": 0,
    "deferred": 0,
    "anchoredElsewhere": 0,
    "companiesTouched": 0,
    "historyAppended": 0,
    "failures": 0,
    "skippedResetArchives": 0,
  }


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


async def _fetch_stranded_candidates(session: AsyncSession) -> list[_StrandedItem]:
  """Matched to a transaction, consumed by neither a journal entry nor a supplier invoice, ordered by id, read in
  full: the per-run bound is on links, not on rows read."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            """SELECT id, company_id, matched_transaction_id, document_id FROM invoice_inbox_items
                WHERE matched_transaction_id IS NOT NULL AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL
                ORDER BY id"""
          )
        )
      ).all()
  except DBAPIError as e:
    raise RuntimeError(str(getattr(e, "orig", e))) from e
  return [
    {"id": str(r.id), "company_id": str(r.company_id), "matched_transaction_id": str(r.matched_transaction_id), "document_id": _s(r.document_id)} for r in rows
  ]


async def _fetch_reset_source_company_ids(session: AsyncSession) -> set[str]:
  """Companies archived by a migration reset. Every row of such a company is immutable
  (block_migration_reset_source_mutation), so a link or stamp there is refused every night. Keyed on the table the
  trigger reads, so the skip and the refusal can never disagree."""
  async with session.begin_nested():
    return {str(c) for c in (await session.execute(text("SELECT source_company_id FROM company_migration_resets"))).scalars()}


@dataclass
class _RunState:
  execute: bool
  actor_id: str
  log: Any
  summary: ReconcileStrandedInboxUnderlagSummary
  # Unlinked items this run may still propagate; decremented as work is claimed.
  budget: int


async def reconcile_stranded_inbox_underlag(
  session: AsyncSession, *, execute: bool, max_items: int | None = None, log: Any = None, actor_id: str | None = None
) -> ReconcileStrandedInboxUnderlagSummary:
  """reconcileStrandedInboxUnderlag: classify (execute=False, the script's dry run) or repair the stranded inbox
  underlag, linking at most `max_items` (default 1000) unlinked items; the run's summary. Never raises."""
  run_log = log if log is not None else structlog.get_logger("transactions/inbox-underlag-reconcile")
  budget = DEFAULT_RECONCILE_MAX_ITEMS if max_items is None else max_items
  summary = _empty_summary(execute)

  try:
    candidates = await _fetch_stranded_candidates(session)
  except PortStub:
    raise
  except Exception as err:
    run_log.error("inbox underlag reconcile: failed to read matched inbox items", error=error_message(err))
    summary["failures"] += 1
    return summary
  summary["scanned"] = len(candidates)

  # A failed read only costs the skip: the trigger still refuses every write in an archive.
  reset_sources: set[str] = set()
  if candidates:
    try:
      reset_sources = await _fetch_reset_source_company_ids(session)
    except DBAPIError as err:
      run_log.warning("inbox underlag reconcile: could not read migration reset archives; none skipped this run", error=str(getattr(err, "orig", err)))

  # Group per company so the resolvers run one batched lookup per tenant.
  by_company: dict[str, list[_StrandedItem]] = {}
  for item in candidates:
    if item["company_id"] in reset_sources:
      summary["skippedResetArchives"] += 1
      continue
    by_company.setdefault(item["company_id"], []).append(item)

  run = _RunState(execute=execute, actor_id=actor_id if actor_id is not None else DEFAULT_RECONCILE_ACTOR_ID, log=run_log, summary=summary, budget=budget)
  for company_id, company_items in by_company.items():
    try:
      await _reconcile_company(session, company_id, company_items, run)
    except PortStub:
      raise
    except Exception as err:
      summary["failures"] += 1
      run_log.error("inbox underlag reconcile: company failed", company_id=company_id, error=error_message(err))

  if summary["truncated"]:
    run_log.warning("inbox underlag reconcile: link budget spent; unlinked items deferred to the next run", max_items=budget, deferred=summary["deferred"])
  # A document anchored to another verifikat never heals by itself and the per-item warning reaches nobody: one error per
  # run with the counts, so the conflicts get a person.
  if summary["anchoredElsewhere"] > 0:
    run_log.error(
      "inbox underlag reconcile: documents anchored to another verifikat need a human",
      anchored_elsewhere=summary["anchoredElsewhere"],
      unlinked_locked=summary["unlinkedLocked"],
      still_unlinked=summary["stillUnlinked"],
      stranded_on_booked=summary["strandedOnBooked"],
    )
  return summary


def _needs_link(before: UnderlagAnchoringResult | None) -> bool:
  """An item needs (and may benefit from) a propagation: unlinked, or unreadable."""
  return before is None or before["status"] == "unlinked"


async def _reconcile_company(session: AsyncSession, company_id: str, company_items: list[_StrandedItem], run: _RunState) -> None:
  summary = run.summary
  tx_ids = list(dict.fromkeys(i["matched_transaction_id"] for i in company_items))
  booked_by_tx = await inbox_underlag.resolve_booked_journal_entry_ids(session, company_id, tx_ids)
  stranded = [i for i in company_items if i["matched_transaction_id"] in booked_by_tx]
  if not stranded:
    return

  summary["companiesTouched"] += 1
  summary["strandedOnBooked"] += len(stranded)

  anchoring_input = [{"id": i["id"], "document_id": i["document_id"], "journalEntryId": booked_by_tx[i["matched_transaction_id"]]} for i in stranded]
  before: Mapping[str, UnderlagAnchoringResult] = await inbox_underlag.resolve_underlag_anchoring(session, company_id, anchoring_input)

  # Only unlinked (or unreadable) items claim budget; settled, conflicting and locked items are counted from the
  # pre-state (re-linking them would no-op or fail identically).
  to_link: set[str] = set()
  for item in stranded:
    if not _needs_link(before.get(item["id"])):
      continue
    if run.budget <= 0:
      summary["deferred"] += 1
      summary["truncated"] = True
      continue
    run.budget -= 1
    to_link.add(item["id"])

  if not run.execute:
    for item in stranded:
      if _summary_deferred(item, before, to_link):
        continue
      _classify(item, before.get(item["id"]), None, run, company_id)
    return

  # Propagate every transaction with link work, plus every transaction whose items already read anchored: the
  # propagation also anchors the transaction's pinned document and stamps settled items. Neither claims budget.
  tx_ids_to_complete: dict[str, None] = {}
  for item in stranded:
    pre = before.get(item["id"])
    if item["id"] in to_link or (pre is not None and pre["status"] == "anchored"):
      tx_ids_to_complete[item["matched_transaction_id"]] = None
  for tx_id in tx_ids_to_complete:
    journal_entry_id = booked_by_tx.get(tx_id)
    if not journal_entry_id:
      continue
    await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, tx_id, journal_entry_id)

  after: Mapping[str, UnderlagAnchoringResult] = (
    await inbox_underlag.resolve_underlag_anchoring(session, company_id, [i for i in anchoring_input if i["id"] in to_link]) if to_link else {}
  )
  repaired_by_tx: dict[str, list[str]] = {}
  for item in stranded:
    if _summary_deferred(item, before, to_link):
      continue
    # Items outside this run's link work keep their pre-state verdict.
    verdict = after.get(item["id"]) if item["id"] in to_link else before.get(item["id"])
    if _classify(item, before.get(item["id"]), verdict, run, company_id):
      repaired_by_tx.setdefault(item["matched_transaction_id"], []).append(item["id"])

  for tx_id, item_ids in repaired_by_tx.items():
    journal_entry_id = booked_by_tx[tx_id]
    try:
      await processing_history.append_processing_history_with_session(
        session,
        processing_history.AppendEventInput(
          company_id=company_id,
          correlation_id=tx_id,
          aggregate_type="BankTransaction",
          aggregate_id=tx_id,
          event_type=INBOX_UNDERLAG_RECONCILED_EVENT,
          payload={"transaction_id": tx_id, "journal_entry_id": journal_entry_id, "inbox_item_ids": item_ids, "source": run.actor_id},
          actor={"type": "system", "id": run.actor_id},
          occurred_at=datetime.now(UTC),
        ),
      )
      summary["historyAppended"] += 1
    except PortStub:
      raise
    except Exception as err:
      # The repair itself is done; a missing changelog row is a logged gap, not a reason to fail the run.
      run.log.error("inbox underlag reconcile: processing_history append failed", company_id=company_id, transaction_id=tx_id, error=error_message(err))  # noqa: TRY400


def _summary_deferred(item: _StrandedItem, before: Mapping[str, UnderlagAnchoringResult], to_link: set[str]) -> bool:
  """An item that needed a link but fell outside this run's budget (already counted as deferred)."""
  return _needs_link(before.get(item["id"])) and item["id"] not in to_link


def _classify(item: _StrandedItem, before: UnderlagAnchoringResult | None, after: UnderlagAnchoringResult | None, run: _RunState, company_id: str) -> bool:
  """Count one item into the summary (`after` is None on a dry run: the pre-state is the verdict). True when this run
  linked the underlag: explicitly unlinked before, anchored after. An unreadable pre-state that reads anchored
  afterwards is not a repair this run can vouch for."""
  summary = run.summary
  # An unreadable document row is unknown, never settled: it stays counted as unlinked so the next run looks again.
  picked = after if run.execute else before
  verdict: UnderlagAnchoringResult = picked if picked is not None else {"status": "unlinked", "document_journal_entry_id": None}
  context = {"company_id": company_id, "inbox_item_id": item["id"], "transaction_id": item["matched_transaction_id"], "document_id": item["document_id"]}
  status = verdict["status"]
  if status == "anchored":
    if run.execute and before is not None and before["status"] in ("unlinked", "unlinked_locked"):
      summary["repaired"] += 1
      return True
    summary["alreadyAnchored"] += 1
    return False
  if status == "unlinked":
    summary["stillUnlinked"] += 1
    run.log.warning(
      "inbox underlag reconcile: document still unlinked after re-run" if run.execute else "inbox underlag reconcile: document unlinked (would link)",
      **context,
    )
    return False
  if status == "unlinked_locked":
    summary["unlinkedLocked"] += 1
    run.log.warning("inbox underlag reconcile: document unlinked and its verifikat sits in a locked period; unlock to link", **context)
    return False
  summary["anchoredElsewhere"] += 1
  run.log.warning(
    "inbox underlag reconcile: document anchored to another verifikat; needs a human", **context, document_journal_entry_id=verdict["document_journal_entry_id"]
  )
  return False
