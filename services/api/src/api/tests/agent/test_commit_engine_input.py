"""What the staged voucher executors and the staged uncategorize hand the engine and the storno service, call by call, against Accounted's
committed fixtures (fixtures/*.engine-input.json, verbatim). Ports of src/lib/pending-operations/__tests__/{ledger-executors,
uncategorize-executor}.engine-input.test.ts.

Every scenario runs in a savepoint that is undone, under the fixture's own ids except the company's, the user's and the year's, which are
rewritten before the comparison. The engine and the storno service are recorders; the rest is the database."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.agent.pending.commit import vouchers
from api.bookkeeping import engine, storno_service
from api.bookkeeping.service import AccountsNotInChartError, CannotReverseNonPostedError, MeaninglessCorrectionError
from api.reconciliation import db
from api.settings import settings
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls
from api.tests.agent.rows import insert_row
from api.tests.banking.conftest import refuse, replica
from api.tests.fixtures.engine_input import calls_without_event_links, event_links_of, left_out, record_engine_call, role_for_kind

pytestmark = pytest.mark.asyncio

FIXTURES = Path(__file__).parent / "fixtures"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
INBOX_ITEM = "00000000-0000-4000-8000-00000000b001"
DOCUMENT = "00000000-0000-4000-8000-00000000d001"
ORIGINAL = "00000000-0000-4000-8000-00000000e100"
REDATED = "00000000-0000-4000-8000-00000000e999"
TRANSACTION = "00000000-0000-4000-8000-00000000b201"
BOOKED = "00000000-0000-4000-8000-00000000e201"
RIVAL = "00000000-0000-4000-8000-00000000e777"

LINES: list[dict[str, Any]] = [
  {"account_number": "5410", "debit_amount": 800, "credit_amount": 0, "line_description": "Skärm"},
  {"account_number": "2641", "debit_amount": 200, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
]
CORRECTED = [{"account_number": "1220", "debit_amount": 800, "credit_amount": 0}, *LINES[1:]]
OPENING = [
  {"account_number": "1930", "debit_amount": 10000, "credit_amount": 0},
  {"account_number": "2081", "debit_amount": 0, "credit_amount": 10000},
]
# What each fixture scenario stages, by its place in the fixture.
LEDGER: list[dict[str, Any]] = [
  {
    "entry_date": "2026-03-12",
    "description": "Skärm till kontoret",
    "fiscal_period_id": PERIOD,
    "voucher_series": "B",
    "notes": "Kvitto mejlat",
    "lines": LINES,
  },
  {"entry_date": "2026-03-13", "description": "Bankavgift", "lines": [LINES[0], {**LINES[2], "credit_amount": 800}]},
  {"entry_date": "2026-01-01", "description": "Ingående balans 2026", "fiscal_period_id": PERIOD, "is_opening_balance": True, "lines": OPENING},
  {
    "entry_date": "2026-03-14",
    "description": "Kvitto Clas Ohlson",
    "fiscal_period_id": PERIOD,
    "inbox_item_id": INBOX_ITEM,
    "document_id": DOCUMENT,
    "lines": LINES,
  },
  {"entry_date": "2026-03-15", "description": "Kvitto Clas Ohlson", "fiscal_period_id": PERIOD, "inbox_item_id": INBOX_ITEM, "lines": LINES},
  {"entry_date": "2026-03-16", "description": "Skärm", "fiscal_period_id": PERIOD, "lines": LINES},
  {"entry_id": ORIGINAL, "description": "Rättelse: inventarie", "allow_deep_chain": True, "lines": CORRECTED},
  {"entry_id": ORIGINAL, "lines": LINES},
  {"entry_id": ORIGINAL, "reversal_date": "2026-03-31", "allow_deep_chain": True},
  {"entry_id": ORIGINAL},
  {"journal_entry_id": REDATED, "new_entry_date": "2025-03-10"},
  {"journal_entry_id": REDATED, "new_entry_date": "2025-03-11", "allow_deep_chain": True},
]
LOST_CLAIM = 4
UNCATEGORIZE = {"transaction_id": TRANSACTION, "journal_entry_id": BOOKED}
CAMEL = {"allow_deep_chain": "allowDeepChain", "in_first_open_period_when_locked": "inFirstOpenPeriodWhenLocked", "business_events": "businessEvents"}


@dataclass
class Run:
  name: str
  operation_id: str
  calls: dict[str, list[list[Any]]] = field(default_factory=dict)
  document_links: list[list[Any]] = field(default_factory=list)
  outcome: dict[str, Any] = field(default_factory=dict)
  events: list[dict[str, Any]] = field(default_factory=list)
  row: dict[str, Any] | None = None


class Recorder:
  """The engine and the storno service of one scenario."""

  def __init__(self, world: CommitWorld, index: int, refuses: bool, run: Run) -> None:
    self.world, self.entry, self.refuses, self.run, self.steals = world, f"00000000-0000-4000-8000-0000000e{index + 1:04d}", refuses, run, index == LOST_CLAIM

  def record(self, name: str, args: list[Any]) -> None:
    self.run.calls.setdefault(name, []).append(record_engine_call(args))

  def posted(self, entry_id: str, entry_date: str = "2026-03-10") -> dict[str, Any]:
    number = {"voucher_series": "A", "voucher_number": 7}
    return {"id": entry_id, "status": "posted", **number, "fiscal_period_id": str(self.world.tenant.fiscal_period_id), "entry_date": entry_date}

  async def create_journal_entry(self, *args: Any) -> dict[str, Any]:
    self.record("createJournalEntry", [{k: v for k, v in a.items() if v is not None} if i == 3 else a for i, a in enumerate(left_out(args))])
    if self.refuses:
      raise AccountsNotInChartError(["5410"])
    async with replica(self.world.session):
      await entry_row(self.world, self.entry)
      if self.steals:
        await self.world.execute("UPDATE invoice_inbox_items SET created_journal_entry_id = :e WHERE id = :i", e=RIVAL, i=INBOX_ITEM)
    return self.posted(self.entry)

  async def reverse_entry(self, *args: Any) -> dict[str, Any]:
    self.record("reverseEntry", left_out(args))
    if self.refuses:
      raise CannotReverseNonPostedError("reversed")
    return self.posted(f"storno-{self.entry}")

  async def correct_entry(self, *args: Any, **options: Any) -> dict[str, Any]:
    return self.pair("correctEntry", args, options, "identical_to_original", "2026-03-10")

  async def recordate_entry(self, *args: Any, **options: Any) -> dict[str, Any]:
    return self.pair("recordateEntry", args, options, "no_date_change", "2025-03-10")

  def pair(self, name: str, args: tuple[Any, ...], options: dict[str, Any], refusal: Any, corrected_date: str) -> dict[str, Any]:
    self.record(name, [*args, {CAMEL.get(key, key): value for key, value in options.items() if value is not None}])
    if self.refuses:
      raise MeaninglessCorrectionError(refusal)
    return {"reversal": self.posted(f"storno-{self.entry}"), "corrected": self.posted(f"correction-{self.entry}", corrected_date)}


async def entry_row(world: CommitWorld, entry_id: str) -> None:
  await insert_row(
    world.session,
    "journal_entries",
    id=entry_id,
    company_id=world.company,
    user_id=world.tenant.user_id,
    fiscal_period_id=world.tenant.fiscal_period_id,
    entry_date=date(2026, 3, 10),
    description="Original",
    source_type="manual",
    status="posted",
    voucher_series="Z",
    voucher_number=int(entry_id[-4:], 16),
  )


@pytest_asyncio.fixture
async def scenarios(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
  """`run(name)`: every scenario of the fixture, each from the same books."""
  await world.chart("1220", "1930", "2081", "2641", "5410")
  async with replica(world.session):
    for entry in (ORIGINAL, REDATED, BOOKED, RIVAL):
      await entry_row(world, entry)
  await insert_row(
    world.session,
    "document_attachments",
    id=DOCUMENT,
    company_id=world.company,
    user_id=world.tenant.user_id,
    file_name="kvitto.pdf",
    storage_path=f"documents/{world.company}/kvitto.pdf",
    sha256_hash="0" * 64,
    mime_type="application/pdf",
    file_size_bytes=1,
  )
  await world.inbox_item(id=INBOX_ITEM)
  await world.transaction(-1000, date(2026, 3, 10), id=TRANSACTION, is_business=True, category="expense_other")
  async with replica(world.session):
    await world.execute("UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=BOOKED, t=TRANSACTION)
  landing = {"target": {"date": "2026-03-10", "fiscal_period_id": PERIOD, "moved": False}, "vatWarning": None}
  monkeypatch.setattr(vouchers, "correction_landing", Calls(landing))
  monkeypatch.setattr(vouchers, "link_open_bank_rows_to_corrected_voucher", Calls(None))
  from_fixture = {COMPANY: str(world.company), USER: str(world.tenant.user_id), PERIOD: str(world.tenant.fiscal_period_id)}

  def rewritten(value: Any, back: bool = False) -> Any:
    said = json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v), ensure_ascii=False)
    for theirs, ours in from_fixture.items():
      said = said.replace(ours, theirs) if back else said.replace(theirs, ours)
    return json.loads(said)

  async def run_one(run: Run, index: int, operation_type: str, params: dict[str, Any]) -> Run:
    recorder = Recorder(world, index, "refuses" in run.name, run)
    links = Calls(None)
    monkeypatch.setattr(vouchers, "link_to_journal_entry", links)
    for name in ("create_journal_entry", "reverse_entry"):
      monkeypatch.setattr(engine, name, getattr(recorder, name))
    for name in ("correct_entry", "recordate_entry"):
      monkeypatch.setattr(storno_service, name, getattr(recorder, name))
    savepoint = await world.session.begin_nested()
    approved = await world.approve(operation_type, rewritten(params), row={"id": run.operation_id}, actor={"type": "user"})
    run.document_links = [record_engine_call(list(args)) for args, _ in links.seen]
    run.outcome = {"status": approved.result["status"], **{key: approved.result.get(key) for key in ("data", "error", "code")}}
    run.events = await db.rows(world.session, "SELECT * FROM business_events WHERE company_id = :c ORDER BY cmin::text::int", {"c": world.company})
    run.row = await world.row("transactions", TRANSACTION)
    await savepoint.rollback()
    for name in ("calls", "document_links", "outcome", "events"):
      setattr(run, name, rewritten(getattr(run, name), back=True))
    return run

  async def run_all(which: str) -> list[Run]:
    names = [scenario["name"] for scenario in fixture(which)]
    staged, first = (LEDGER, 1) if which == "ledger_executors" else ([UNCATEGORIZE] * 2, 101)
    return [
      await run_one(Run(name, f"00000000-0000-4000-8000-0000000c{first + index:04d}"), index, name.partition(":")[0], params)
      for index, (name, params) in enumerate(zip(names, staged, strict=True))
    ]

  yield run_all


def fixture(which: str) -> list[dict[str, Any]]:
  return json.loads((FIXTURES / f"{which}.engine-input.json").read_text())


def recorded(run: Run, which: str) -> dict[str, Any]:
  if which == "ledger_executors":
    return {"name": run.name, "calls": run.calls, "documentLinks": run.document_links, "outcome": run.outcome}
  row = run.row or {}
  reset = {key: row[key] for key in ("is_business", "category", "journal_entry_id")}
  return {
    "name": run.name,
    "calls": run.calls.get("reverseEntry", []),
    "outcome": run.outcome,
    "transactionUpdates": [] if any(value is not None for value in reset.values()) else [reset],
  }


def without_options(run: Run) -> dict[str, list[list[Any]]]:
  """The calls without their event links and without the options that leaves empty."""
  calls = calls_without_event_links(run.calls)
  return {name: [[len(call) - 2, *call[1:-1]] if call[-1] == {} else call for call in made] for name, made in calls.items()}


@pytest.mark.parametrize("which", ["ledger_executors", "uncategorize_executor"])
class TestEngineInput:
  async def test_hands_the_engine_exactly_what_it_got_before_the_port(self, scenarios: Any, which: str) -> None:
    runs = await scenarios(which)
    for run, expected in zip(runs, fixture(which), strict=True):
      assert recorded(run, which) == expected, run.name
      assert run.events == [], run.name

  async def test_shadow_adds_only_the_event_links(self, scenarios: Any, which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await scenarios(which)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    for run, before in zip(await scenarios(which), off, strict=True):
      assert (run.outcome, run.document_links, without_options(run)) == (before.outcome, before.document_links, without_options(before)), run.name
      links = [link for calls in run.calls.values() for call in calls for link in event_links_of(call)]
      # The event of a posting the engine refused goes with the executor's savepoint.
      if "refuses" in run.name:
        assert (bool(links), run.events) == (True, []), run.name
        continue
      assert links == [{"id": event["id"], "role": role_for_kind(event["kind"]), "onFailure": "log"} for event in run.events], run.name
      assert run.events, run.name

  async def test_shadow_books_also_when_the_event_is_refused(self, scenarios: Any, world: CommitWorld, which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await scenarios(which)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    async with refuse(world.session, "business_events", "INSERT", "business_events refused", "42501"):
      refused = await scenarios(which)
    assert [recorded(run, which) for run in refused] == [recorded(run, which) for run in off]

  async def test_strict_stops_before_the_engine_when_the_event_is_refused(
    self, scenarios: Any, world: CommitWorld, which: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    async with refuse(world.session, "business_events", "INSERT", "business_events refused", "42501"):
      refused = await scenarios(which)
    for run in refused:
      assert (run.calls, run.document_links, run.outcome["status"]) == ({}, [], "failed"), run.name
      assert (run.row or {})["journal_entry_id"] == BOOKED, run.name

  async def test_the_events_name_the_approval_as_their_evidence(self, scenarios: Any, which: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await scenarios(which)
    for run in runs:
      for event in run.events:
        assert (event["pending_operation_id"], event["actor_type"]) == (run.operation_id, "user"), run.name
        assert event["evidence"]["link_evidence"] == {"pending_operation_id": run.operation_id}, run.name
    said = [[(event["kind"], event["subject_type"], event["subject_id"], event["evidence"]["link_basis"]) for event in run.events] for run in runs]
    approved, derived = "agent_proposed_user_approved", "system_derived"
    if which == "uncategorize_executor":
      assert said == [[("ledger.storno", "transaction", TRANSACTION, approved)], []]
      return
    assert said[0] == [("ledger.manual", None, None, approved)]
    assert [event["kind"] for event in runs[2].events] == ["ledger.opening_balance"]
    assert [str(runs[index].events[0]["occurred_on"]) for index in (0, 2)] == ["2026-03-12", "2026-01-01"]
    kvitto = runs[3].events[0]["evidence"]
    assert (kvitto["inbox_item_id"], kvitto["document_id"]) == (INBOX_ITEM, DOCUMENT)
    assert said[4] == [("ledger.manual", None, None, approved), ("ledger.storno", "inbox_item", INBOX_ITEM, derived)]
    assert said[6] == [("ledger.storno", "journal_entry", ORIGINAL, approved), ("ledger.correction", "journal_entry", ORIGINAL, approved)]
    assert said[8] == [("ledger.storno", "journal_entry", ORIGINAL, approved)]
    assert [(event["kind"], event["subject_id"]) for event in runs[10].events] == [("ledger.storno", REDATED), ("ledger.correction", REDATED)]
