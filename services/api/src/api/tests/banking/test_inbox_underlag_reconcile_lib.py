"""Port of src/lib/transactions/__tests__/inbox-underlag-reconcile.test.ts (16): reconcile_stranded_inbox_underlag
(api.transactions.inbox_underlag_reconcile).

As in the TS, the shared underlag helpers (resolveBookedJournalEntryIds, resolveUnderlagAnchoring,
propagateUnderlagForBookedTransaction; covered by test_inbox_underlag_lib.py) and the processing-history append are
replaced by recorders, so the run's own logic is under test. The candidate scan is real: the TS's queued page of
items is invoice_inbox_items rows (FK enforcement off, ids that sort in the TS's order). The scan is one direct query
where the TS paged 1000 rows at a time, so the paging case checks that a 1001-row scan is read whole.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.audit import processing_history
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.tenancy.conftest import make_company
from api.transactions import inbox_underlag
from api.transactions.inbox_underlag_reconcile import INBOX_UNDERLAG_RECONCILED_EVENT, reconcile_stranded_inbox_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def uid(n: int) -> str:
  """An id that sorts as the TS's queue order (the scan is ORDER BY id)."""
  return f"00000000-0000-4000-8000-{n:012d}"


TX1, TX2, TX3, TX4, TX5 = (uid(9_000_000 + n) for n in range(1, 6))
JE1, JE2, JE3, JE4, JE5 = (uid(8_000_000 + n) for n in range(1, 6))


class Log:
  def __init__(self) -> None:
    self.lines: list[tuple[str, str, dict[str, Any]]] = []

  def _add(self, level: str, message: str, **context: Any) -> None:
    self.lines.append((level, message, context))

  def info(self, message: str, **context: Any) -> None:
    self._add("info", message, **context)

  def warning(self, message: str, **context: Any) -> None:
    self._add("warning", message, **context)

  def error(self, message: str, **context: Any) -> None:
    self._add("error", message, **context)

  def has(self, level: str, fragment: str, **expected: Any) -> bool:
    return any(lv == level and fragment in msg and all(ctx.get(k) == v for k, v in expected.items()) for lv, msg, ctx in self.lines)


def anchoring(entries: dict[str, str]) -> dict[str, dict[str, Any]]:
  return {i: {"status": s, "document_journal_entry_id": "je-other" if s == "anchored_elsewhere" else None} for i, s in entries.items()}


class Reconcile:
  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, companies: tuple[UUID, UUID], user: User) -> None:
    self.session = session
    self.c1, self.c2 = (str(c) for c in companies)
    self.user = user
    self.log = Log()
    self.booked: Callable[[str], dict[str, str]] | dict[str, str] = {}
    self.anchoring: list[Any] = []  # answers in call order; a callable answers per company
    self.resolve_booked_calls: list[tuple[str, list[str]]] = []
    self.anchoring_calls: list[tuple[str, list[dict[str, Any]]]] = []
    self.propagated: list[tuple[str, str, str]] = []
    self.history: list[Any] = []
    self.history_error: Exception | None = None
    self.item_ids: dict[str, str] = {}
    self._n = 0

    async def resolve_booked(_session: Any, company_id: Any, tx_ids: list[str]) -> dict[str, str]:
      self.resolve_booked_calls.append((str(company_id), list(tx_ids)))
      booked = self.booked(str(company_id)) if callable(self.booked) else self.booked
      return {t: je for t, je in booked.items() if t in tx_ids}

    async def resolve_anchoring(_session: Any, company_id: Any, items: list[dict[str, Any]]) -> dict[str, Any]:
      self.anchoring_calls.append((str(company_id), list(items)))
      answer = self.anchoring.pop(0) if isinstance(self.anchoring, list) and self.anchoring else self.anchoring
      if callable(answer):
        answer = answer(str(company_id))
      return {self.item_ids[k]: v for k, v in (answer or {}).items()}

    async def propagate(_session: Any, company_id: Any, tx_id: str, journal_entry_id: str) -> None:
      self.propagated.append((str(company_id), tx_id, journal_entry_id))

    async def append(_session: Any, event: Any) -> UUID:
      if self.history_error is not None:
        raise self.history_error
      self.history.append(event)
      return UUID(uid(1))

    monkeypatch.setattr(inbox_underlag, "resolve_booked_journal_entry_ids", resolve_booked)
    monkeypatch.setattr(inbox_underlag, "resolve_underlag_anchoring", resolve_anchoring)
    monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
    monkeypatch.setattr(processing_history, "append_processing_history_with_session", append)

  async def item(self, name: str, company: str, tx: str, doc: str | None | bool = True) -> str:
    """item(id, company, tx, doc = `doc-${id}`): an inbox item matched to `tx`, unconsumed."""
    self._n += 1
    item_id = uid(self._n)
    self.item_ids[name] = item_id
    document = uid(5_000_000 + self._n) if doc is True else doc
    async with replica(self.session):
      await self.session.execute(
        text(
          """INSERT INTO invoice_inbox_items (id, user_id, company_id, status, matched_transaction_id, document_id)
             VALUES (:id, :u, :c, 'received', :t, :d)"""
        ),
        {"id": item_id, "u": self.user.id, "c": company, "t": tx, "d": document},
      )
    return item_id

  def name(self, item_id: str) -> str:
    return next(k for k, v in self.item_ids.items() if v == item_id)

  async def run(self, **opts: Any) -> dict[str, Any]:
    return dict(await reconcile_stranded_inbox_underlag(self.session, log=self.log, **opts))


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Reconcile:
  c1 = await make_company(session, user)
  c2 = await make_company(session, user, name="Beta AB", active=False)
  return Reconcile(session, monkeypatch, (c1, c2), user)


def _subset(summary: dict[str, Any], expected: dict[str, Any]) -> None:
  assert {k: summary[k] for k in expected} == expected


async def test_dry_run_classifies_without_writing_and_counts_stranded_items(world: Reconcile) -> None:
  i1 = await world.item("i1", world.c1, TX1)
  i2 = await world.item("i2", world.c1, TX2)
  await world.item("i3", world.c1, TX3)
  # TX3 is not booked: its item is scanned but not stranded.
  world.booked = {TX1: JE1, TX2: JE2}
  world.anchoring = [anchoring({"i1": "unlinked", "i2": "anchored_elsewhere"})]
  async with statements(world.session) as seen:
    summary = await world.run(execute=False)
  _subset(
    summary,
    {
      "execute": False, "scanned": 3, "truncated": False, "strandedOnBooked": 2, "repaired": 0, "stillUnlinked": 1, "anchoredElsewhere": 1,
      "companiesTouched": 1, "historyAppended": 0, "failures": 0,
    },
  )  # fmt: skip
  assert world.propagated == []
  assert world.history == []
  assert len(world.anchoring_calls) == 1
  doc = await _doc_of(world, i1), await _doc_of(world, i2)
  assert world.anchoring_calls[0] == (
    world.c1,
    [{"id": i1, "document_id": doc[0], "journalEntryId": JE1}, {"id": i2, "document_id": doc[1], "journalEntryId": JE2}],
  )
  assert not any(s.lstrip().upper().startswith("UPDATE INVOICE_INBOX_ITEMS") for s in seen)


async def _doc_of(world: Reconcile, item_id: str) -> str | None:
  value = (await world.session.execute(text("SELECT document_id FROM invoice_inbox_items WHERE id = :id"), {"id": item_id})).scalar_one()
  return None if value is None else str(value)


async def test_execute_propagates_unlinked_and_anchored_transactions_but_logs_history_only_for_repaired_ones(world: Reconcile) -> None:
  i1 = await world.item("i1", world.c1, TX1)
  await world.item("i2", world.c1, TX1)
  await world.item("i3", world.c1, TX2)
  world.booked = {TX1: JE1, TX2: JE2}
  world.anchoring = [anchoring({"i1": "unlinked", "i2": "anchored", "i3": "anchored"}), anchoring({"i1": "anchored"})]
  summary = await world.run(execute=True, actor_id="test-actor")
  assert len(world.propagated) == 2
  assert (world.c1, TX1, JE1) in world.propagated
  assert (world.c1, TX2, JE2) in world.propagated
  assert len(world.anchoring_calls) == 2
  assert world.anchoring_calls[1] == (world.c1, [{"id": i1, "document_id": await _doc_of(world, i1), "journalEntryId": JE1}])
  _subset(
    summary, {"strandedOnBooked": 3, "repaired": 1, "alreadyAnchored": 2, "stillUnlinked": 0, "anchoredElsewhere": 0, "historyAppended": 1, "failures": 0}
  )
  [event] = world.history
  assert str(event.company_id) == world.c1
  assert event.aggregate_type == "BankTransaction"
  assert event.aggregate_id == TX1
  assert event.correlation_id == TX1
  assert event.event_type == INBOX_UNDERLAG_RECONCILED_EVENT
  assert event.payload == {"transaction_id": TX1, "journal_entry_id": JE1, "inbox_item_ids": [i1], "source": "test-actor"}
  assert event.actor == {"type": "system", "id": "test-actor"}


async def test_counts_a_link_that_failed_again_as_still_unlinked_and_appends_nothing(world: Reconcile) -> None:
  i1 = await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = [anchoring({"i1": "unlinked"}), anchoring({"i1": "unlinked"})]
  summary = await world.run(execute=True)
  _subset(summary, {"repaired": 0, "stillUnlinked": 1, "historyAppended": 0})
  assert world.history == []
  # A link that failed is retried by the next run: no error for it.
  assert not world.log.has("error", "")
  assert world.log.has("warning", "still unlinked", inbox_item_id=i1, transaction_id=TX1)


async def test_counts_a_document_anchored_to_another_verifikat_as_a_conflict_greppable_by_its_verifikat(world: Reconcile) -> None:
  i1 = await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  # Settled from the pre-state alone: no propagation, no after-read.
  world.anchoring = anchoring({"i1": "anchored_elsewhere"})  # type: ignore[assignment]
  summary = await world.run(execute=True)
  _subset(summary, {"repaired": 0, "anchoredElsewhere": 1, "historyAppended": 0})
  assert world.propagated == []
  assert len(world.anchoring_calls) == 1
  assert world.history == []
  assert world.log.has("warning", "another verifikat", inbox_item_id=i1, document_journal_entry_id="je-other")
  # The warning reaches nobody: the run says it once as an error, with the counts.
  assert [(msg, ctx) for level, msg, ctx in world.log.lines if level == "error"] == [
    (
      "inbox underlag reconcile: documents anchored to another verifikat need a human",
      {"anchored_elsewhere": 1, "unlinked_locked": 0, "still_unlinked": 0, "stranded_on_booked": 1},
    )
  ]


async def test_treats_an_item_the_anchoring_read_could_not_classify_as_unlinked_never_repaired(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = [{}, {}]
  summary = await world.run(execute=True)
  _subset(summary, {"repaired": 0, "stillUnlinked": 1, "historyAppended": 0})


async def test_groups_per_company_and_skips_companies_with_no_booked_matches(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  await world.item("i2", world.c2, TX2)
  world.booked = lambda company: {TX1: JE1} if company == world.c1 else {}
  world.anchoring = [anchoring({"i1": "unlinked"}), anchoring({"i1": "anchored"})]
  summary = await world.run(execute=True)
  assert (world.c1, [TX1]) in world.resolve_booked_calls
  assert (world.c2, [TX2]) in world.resolve_booked_calls
  _subset(summary, {"scanned": 2, "strandedOnBooked": 1, "companiesTouched": 1, "repaired": 1})
  assert len(world.propagated) == 1


async def test_skips_companies_archived_by_a_migration_reset_no_resolve_no_write_counted(world: Reconcile) -> None:
  """Since 2026-10-02 the daily run retried items of a company archived by a migration reset and the immutability trigger
  refused every write."""
  await world.item("i1", world.c1, TX1)
  await world.item("i2", world.c2, TX2)
  await world.item("i3", world.c2, TX3)
  async with replica(world.session):
    await world.session.execute(
      text("""
        INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
        VALUES (:s, :r, 'the owner restarted the migration', '{}'::jsonb, '{}'::jsonb)
      """),
      {"s": world.c2, "r": world.c1},
    )
  world.booked = {TX1: JE1}
  world.anchoring = [anchoring({"i1": "unlinked"}), anchoring({"i1": "anchored"})]
  summary = await world.run(execute=True)
  assert world.resolve_booked_calls == [(world.c1, [TX1])]
  assert world.propagated == [(world.c1, TX1, JE1)]
  _subset(summary, {"scanned": 3, "skippedResetArchives": 2, "repaired": 1, "failures": 0})


async def test_still_runs_skipping_nothing_when_the_reset_archives_cannot_be_read(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = [anchoring({"i1": "unlinked"}), anchoring({"i1": "anchored"})]
  async with failing_statement(world.session, "FROM company_migration_resets", "connection reset"):
    summary = await world.run(execute=True)
  _subset(summary, {"skippedResetArchives": 0, "repaired": 1, "failures": 0})
  assert world.log.has("warning", "migration reset archives")


async def test_reads_every_candidate_and_spends_max_items_on_unlinked_items_only_deferring_the_rest(world: Reconcile) -> None:
  for name, company, tx in (
    ("a1", world.c1, TX1),
    ("a2", world.c1, TX1),
    ("e1", world.c1, TX2),
    ("u1", world.c1, TX3),
    ("u2", world.c2, TX4),
    ("u3", world.c2, TX5),
  ):
    await world.item(name, company, tx)
  world.booked = lambda company: {TX1: JE1, TX2: JE2, TX3: JE3} if company == world.c1 else {TX4: JE4, TX5: JE5}
  world.anchoring = lambda company: (  # type: ignore[assignment]
    anchoring({"a1": "anchored", "a2": "anchored", "e1": "anchored_elsewhere", "u1": "unlinked"})
    if company == world.c1
    else anchoring({"u2": "unlinked", "u3": "unlinked"})
  )
  async with statements(world.session) as seen:
    summary = await world.run(execute=True, max_items=2)
  # One read of every candidate (the TS's single `range(0, 999)` page).
  assert len([s for s in seen if "FROM invoice_inbox_items" in s]) == 1
  _subset(summary, {"scanned": 6, "strandedOnBooked": 6, "alreadyAnchored": 2, "anchoredElsewhere": 1, "deferred": 1, "truncated": True})
  assert len(world.propagated) == 3
  assert (world.c1, TX1, JE1) in world.propagated
  assert (world.c1, TX3, JE3) in world.propagated
  assert (world.c2, TX4, JE4) in world.propagated
  assert (world.c1, TX2, JE2) not in world.propagated
  assert (world.c2, TX5, JE5) not in world.propagated
  assert world.log.has("warning", "link budget spent", max_items=2, deferred=1)


async def test_pages_through_more_than_one_page_of_candidates(world: Reconcile) -> None:
  await world.session.execute(text("SET LOCAL session_replication_role = replica"))
  await world.session.execute(
    text("""
      INSERT INTO invoice_inbox_items (id, user_id, company_id, status, matched_transaction_id, document_id)
      SELECT gen_random_uuid(), :u, :c, 'received', :t, gen_random_uuid() FROM generate_series(1, 1001)
    """),
    {"u": world.user.id, "c": world.c1, "t": TX1},
  )
  await world.session.execute(text("SET LOCAL session_replication_role = origin"))
  world.booked = {}
  summary = await world.run(execute=False)
  assert summary["scanned"] == 1001
  assert summary["truncated"] is False


async def test_still_propagates_a_transaction_whose_only_item_is_anchored_so_an_unlinked_pin_is_repaired(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  await world.item("i2", world.c1, TX2, None)
  world.booked = {TX1: JE1, TX2: JE2}
  world.anchoring = anchoring({"i1": "anchored", "i2": "anchored"})  # type: ignore[assignment]
  summary = await world.run(execute=True, max_items=0)
  assert len(world.propagated) == 2
  assert (world.c1, TX1, JE1) in world.propagated
  assert (world.c1, TX2, JE2) in world.propagated
  assert len(world.anchoring_calls) == 1
  _subset(summary, {"strandedOnBooked": 2, "repaired": 0, "alreadyAnchored": 2, "deferred": 0, "truncated": False, "historyAppended": 0})
  assert world.history == []


async def test_counts_a_locked_period_item_separately_never_propagates_it_and_appends_nothing(world: Reconcile) -> None:
  i1 = await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = anchoring({"i1": "unlinked_locked"})  # type: ignore[assignment]
  summary = await world.run(execute=True)
  _subset(summary, {"strandedOnBooked": 1, "repaired": 0, "stillUnlinked": 0, "unlinkedLocked": 1, "deferred": 0, "truncated": False, "historyAppended": 0})
  assert world.propagated == []
  assert world.history == []
  assert world.log.has("warning", "locked period", inbox_item_id=i1)


async def test_does_not_count_an_unreadable_pre_state_that_reads_anchored_afterwards_as_repaired(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = [{}, anchoring({"i1": "anchored"})]
  summary = await world.run(execute=True)
  assert len(world.propagated) == 1
  _subset(summary, {"repaired": 0, "alreadyAnchored": 1, "historyAppended": 0})
  assert world.history == []


async def test_returns_a_zero_summary_with_one_failure_when_the_scan_errors_without_throwing(world: Reconcile) -> None:
  async with failing_statement(world.session, "FROM invoice_inbox_items", "connection reset"):
    summary = await world.run(execute=True)
  _subset(summary, {"scanned": 0, "strandedOnBooked": 0, "repaired": 0, "failures": 1})
  assert world.propagated == []


async def test_counts_a_failing_company_and_continues_with_the_next_one(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  await world.item("i2", world.c2, TX2)

  def booked(company: str) -> dict[str, str]:
    if company == world.c1:
      raise RuntimeError("resolver blew up")
    return {TX2: JE2}

  world.booked = booked
  world.anchoring = [anchoring({"i2": "unlinked"}), anchoring({"i2": "anchored"})]
  summary = await world.run(execute=True)
  _subset(summary, {"failures": 1, "companiesTouched": 1, "repaired": 1})
  assert (world.c2, TX2, JE2) in world.propagated


async def test_keeps_the_repair_when_the_history_append_fails(world: Reconcile) -> None:
  await world.item("i1", world.c1, TX1)
  world.booked = {TX1: JE1}
  world.anchoring = [anchoring({"i1": "unlinked"}), anchoring({"i1": "anchored"})]
  world.history_error = RuntimeError("fk violation")
  summary = await world.run(execute=True)
  _subset(summary, {"repaired": 1, "historyAppended": 0, "failures": 0})
  assert world.log.has("error", "processing_history append failed", transaction_id=TX1)
