"""Port of src/lib/bookkeeping/accruals/__tests__/service.engine-input.test.ts (4 cases).

Posting port, step 2g: what the accrual schedule service hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/accruals_service.engine-input.json, copied verbatim), taken before the producer
went through the port: the monthly dissolutions create_accrual_schedule posts at once and post_due_installments posts as
the months begin, dissolve_schedule_now's one verifikat for the rest, and the stornos cancel_schedules_for_source makes
when the invoice is credited. Every argument of every engine call is recorded, in order, trailing absent ones dropped.
The schedules and their months are real rows, in a company per scenario; the ids recorded are mapped to the fixture's.

A month is a draft committed together with its own row (commit_accrual_installment), the rest of a schedule one draft
committed together with every pending month (commit_accrual_dissolution). Both come with service.ts at f55bc8614, so the
first case is behind the pin until bookkeeping.delta.18 lands.

Not run, though in the fixture: the three scenarios named "before the function exists", a database without the two
commit functions (PGRST202, outcome posted_unclaimed). Both are engine code here, so they cannot be missing.

The other three cases run the scenarios with POSTING_EVENTS=shadow; the posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent.commit_scope import run_in_operation_commit
from api.bookkeeping import accruals_service, engine
from api.bookkeeping.accruals_service import AccrualScheduleSpec
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import EntryAlreadyReversedError
from api.common.dates import today_iso_stockholm
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches
from api.tests.fixtures.engine_input import UNDEFINED, event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_user, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "accruals_service.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
CREATOR = "00000000-0000-4000-8000-00000000a002"
P2025 = "00000000-0000-4000-8000-00000000f025"
P2026 = "00000000-0000-4000-8000-00000000f026"
SCHEDULE = "00000000-0000-4000-8000-0000000a5001"
SUPPLIER_INVOICE = "00000000-0000-4000-8000-0000000b0001"
INVOICE = "00000000-0000-4000-8000-0000000b0002"
OPERATION = "00000000-0000-4000-8000-0000000c0001"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
# A scenario of a database without the commit functions (see the module docstring).
NO_FUNCTION = "before the function exists"
# The engine calls that carry a business event link while the port is on.
LINKED_CALLS = ("createJournalEntry", "createDraftEntry", "reverseEntry")

EXPENSE: dict[str, Any] = {
  "direction": "expense",
  "balance_account": "1710",
  "target_account": "6310",
  "total_amount_sek": 12000,
  "period_start": "2026-01-01",
  "period_end": "2026-12-31",
  "description": "Företagsförsäkring 2026",
}

ACCRUED_COST: dict[str, Any] = {
  "direction": "expense",
  "balance_account": "2990",
  "target_account": "5310",
  "total_amount_sek": 4000,
  "period_start": "2025-11-01",
  "period_end": "2025-12-31",
  "description": "El november och december 2025",
}

REVENUE: dict[str, Any] = {
  "direction": "revenue",
  "balance_account": "2970",
  "target_account": "3001",
  "total_amount_sek": 24000,
  "period_start": "2026-02-01",
  "period_end": "2026-07-31",
  "description": "Supportavtal februari till juli 2026",
  "dimensions": {"6": "P-100"},
}


@dataclass
class World:
  """One scenario's company, with the ids its rows have in the fixture."""

  session: AsyncSession
  seeded: Seeded
  creator: UUID
  p2025: UUID
  supplier_invoice: str = field(default_factory=lambda: str(uuid4()))
  invoice: str = field(default_factory=lambda: str(uuid4()))
  schedule_id: str = ""
  ids: dict[str, str] = field(default_factory=dict)

  @property
  def company(self) -> UUID:
    return self.seeded.company_id

  @property
  def user(self) -> UUID:
    return self.seeded.user_id

  def spec(self, spec: dict[str, Any]) -> AccrualScheduleSpec:
    source = {"supplier_invoice_id": self.supplier_invoice} if spec["direction"] == "expense" else {"invoice_id": self.invoice}
    return AccrualScheduleSpec(**spec, **source)


@dataclass(frozen=True)
class Month:
  period_month: str
  amount: int
  # The posted month's verifikat as the fixture names it; None for a pending month.
  entry: str | None = None


@dataclass(frozen=True)
class Scenario:
  name: str
  run: Callable[[World], Awaitable[Any]]
  # The schedule in the table before the door runs, and its posting floor (none: the door inserts it).
  schedule: tuple[dict[str, Any], str] | None = None
  installments: tuple[Month, ...] = ()
  # commit_accrual_installment and commit_accrual_dissolution find the months taken.
  not_pending: bool = False
  # A storno the engine answers with EntryAlreadyReversedError.
  already_reversed: str | None = None
  # The door ends in an error.
  fails: bool = False


def _create(spec: dict[str, Any], floor: str, today: str) -> Callable[[World], Awaitable[Any]]:
  return lambda w: accruals_service.create_accrual_schedule(w.session, w.company, w.user, w.spec(spec), posting_floor_date=floor, today=today)


def _dissolve(w: World) -> Awaitable[Any]:
  return accruals_service.dissolve_schedule_now(w.session, w.company, w.user, w.schedule_id, today="2026-06-10")


REST_OF_REVENUE = (Month("2026-06-01", 4000), Month("2026-07-01", 4000))

SCENARIOS = [
  Scenario(
    "a förutbetald kostnad created: January on the posting floor, February and March on the first of the month",
    _create(EXPENSE, "2026-01-15", "2026-03-10"),
  ),
  Scenario("an upplupen kostnad created: each month on its last day, before the invoice", _create(ACCRUED_COST, "2026-01-10", "2026-01-12")),
  Scenario("a förutbetald intäkt created on a project: its bag on both lines", _create(REVENUE, "2026-02-01", "2026-03-10")),
  Scenario(
    "the cron finds a month another run took first: its draft is not committed and nothing is stornoed",
    lambda w: accruals_service.post_due_installments(w.session, w.company, today="2026-04-05"),
    schedule=(EXPENSE, "2026-01-15"),
    installments=(Month("2026-04-01", 1000),),
    not_pending=True,
  ),
  Scenario("the rest dissolved now in one verifikat", _dissolve, schedule=(REVENUE, "2026-02-01"), installments=REST_OF_REVENUE),
  Scenario(
    "the rest dissolved now while the cron posted a month: its draft is not committed and nothing is stornoed",
    _dissolve,
    schedule=(REVENUE, "2026-02-01"),
    installments=REST_OF_REVENUE,
    not_pending=True,
    fails=True,
  ),
  Scenario(
    "the invoice credited: each posted month stornoed, on the credit date inside its own year, else on its own date",
    lambda w: accruals_service.cancel_schedules_for_source(w.session, w.company, w.user, supplier_invoice_id=w.supplier_invoice, reversal_date="2026-02-20"),
    schedule=(ACCRUED_COST, "2026-01-10"),
    installments=(
      Month("2025-11-01", 2000, "je-nov"),
      Month("2025-12-01", 2000, "je-dec"),
      Month("2026-01-01", 2000, "je-jan"),
      Month("2026-02-01", 2000),
    ),
    already_reversed="je-dec",
  ),
]


@pytest_asyncio.fixture(autouse=True)
async def _sources_unread(session: AsyncSession) -> None:
  """A schedule names its source invoice (CHECK); the invoice itself is not what these cases read."""
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_invoice_id_fkey"))


async def insert_entry(w: World, entry_date: date, status: str) -> str:
  """A posted month's verifikat: only its status, date and fiscal year are read. One the engine answers as already
  reversed is stored so, without a correction, so nothing live is found in its place."""
  period = w.p2025 if entry_date.year == 2025 else w.seeded.fiscal_period_id
  return await scalar(
    w.session,
    """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type, status,
                                    committed_at)
       VALUES (:u, :c, :p, 'H', :n, :d, 'Periodisering', 'accrual', :status, now()) RETURNING id::text""",
    u=w.creator,
    c=w.company,
    p=period,
    n=entry_date.month,
    d=entry_date,
    status=status,
  )


async def seed_scenario(session: AsyncSession, scenario: Scenario) -> World:
  seeded = await seed_company(session)
  period_2025 = await insert_fiscal_period(
    session, seeded.user_id, seeded.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
  )
  w = World(session, seeded, await insert_user(session), period_2025)
  w.ids = {
    str(w.company): COMPANY,
    str(w.user): USER,
    str(w.creator): CREATOR,
    str(w.p2025): P2025,
    str(seeded.fiscal_period_id): P2026,
    w.supplier_invoice: SUPPLIER_INVOICE,
    w.invoice: INVOICE,
  }
  if scenario.schedule is None:
    return w
  spec, floor = scenario.schedule
  expense = spec["direction"] == "expense"
  # Replica role: the rows stand as the table holds them, without the doors that would have written them.
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  w.schedule_id = await scalar(
    session,
    """INSERT INTO accrual_schedules (user_id, company_id, direction, supplier_invoice_id, invoice_id, balance_account, target_account, total_amount,
                                      period_start, period_end, months, posting_floor_date, status, description, dimensions)
       VALUES (:u, :c, :dir, CAST(:si AS uuid), CAST(:inv AS uuid), :bal, :target, :total, :start, :end, :n, :floor, 'active', :d,
               CAST(:bag AS jsonb)) RETURNING id::text""",
    u=w.creator,
    c=w.company,
    dir=spec["direction"],
    si=w.supplier_invoice if expense else None,
    inv=None if expense else w.invoice,
    bal=spec["balance_account"],
    target=spec["target_account"],
    total=spec["total_amount_sek"],
    start=date.fromisoformat(spec["period_start"]),
    end=date.fromisoformat(spec["period_end"]),
    n=len(scenario.installments),
    floor=date.fromisoformat(floor),
    d=spec["description"],
    bag=json.dumps(spec.get("dimensions") or {}),
  )
  for month in scenario.installments:
    period_month = date.fromisoformat(month.period_month)
    status = "reversed" if month.entry == scenario.already_reversed else "posted"
    entry = await insert_entry(w, period_month, status) if month.entry else None
    if entry and month.entry:
      w.ids[entry] = month.entry
    await session.execute(
      text("""
        INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status, journal_entry_id, posted_at)
        VALUES (:u, :c, CAST(:s AS uuid), :m, :a, :status, CAST(CAST(:je AS text) AS uuid), CASE WHEN :status = 'posted' THEN now() END)
      """),
      {
        "u": w.creator,
        "c": w.company,
        "s": w.schedule_id,
        "m": period_month,
        "a": month.amount,
        "status": "posted" if entry else "pending",
        "je": entry,
      },
    )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return w


async def mark_posted(w: World, months: list[str], entry_id: str) -> None:
  """What the commit function does to the months; the draft itself was never written."""
  await w.session.execute(text("SET LOCAL session_replication_role = replica"))
  await w.session.execute(
    text("UPDATE accrual_schedule_installments SET status = 'posted', journal_entry_id = CAST(:je AS uuid), posted_at = now() WHERE id::text = ANY(:ids)"),
    {"je": entry_id, "ids": months},
  )
  await w.session.execute(text("SET LOCAL session_replication_role = origin"))


async def fixture_ids(w: World) -> dict[str, str]:
  """The run's ids as the fixture's; the schedule's months are numbered in order."""
  rows = await w.session.execute(
    text("SELECT id::text, schedule_id::text FROM accrual_schedule_installments WHERE company_id = :c ORDER BY period_month"), {"c": w.company}
  )
  ids = dict(w.ids)
  for i, (installment_id, schedule_id) in enumerate(rows.all()):
    ids[installment_id] = f"00000000-0000-4000-8000-{i + 1:012d}"
    ids[schedule_id] = SCHEDULE
  return ids


def patch_engine(monkeypatch: pytest.MonkeyPatch, scenario: Scenario, w: World, calls: list[list[Any]]) -> None:
  """The engine as the TS mocked it: every door recorded with its arguments, a run's verifikat named je-1, je-2, ..."""
  numbered = 0

  def recorder(name: str) -> Callable[..., None]:
    def record(*args: Any, **kwargs: Any) -> None:
      positional = [UNDEFINED if i > 0 and a is None else a for i, a in enumerate(args)]
      calls.append([name, *record_engine_call([*positional, *([kwargs] if kwargs else [])])])

    return record

  def next_entry() -> str:
    nonlocal numbered
    numbered += 1
    entry_id = str(uuid4())
    w.ids[entry_id] = f"je-{numbered}"
    return entry_id

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("createJournalEntry")(*args, **kwargs)
    return {"id": next_entry(), "voucher_series": "H", "voucher_number": numbered, "entry_date": args[3]["entry_date"]}

  async def create_draft_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("createDraftEntry")(*args, **kwargs)
    return {"id": next_entry()}

  async def commit_accrual_installment(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("commitAccrualInstallment")(*args, **kwargs)
    if scenario.not_pending:
      return {"outcome": "not_pending"}
    await mark_posted(w, [str(args[4])], args[3]["id"])
    return {"outcome": "posted", "entry": {"id": args[3]["id"]}}

  async def commit_accrual_dissolution(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("commitAccrualDissolution")(*args, **kwargs)
    if scenario.not_pending:
      return {"outcome": "not_pending"}
    await mark_posted(w, [str(i) for i in args[4]["installmentIds"]], args[3]["id"])
    return {"outcome": "posted", "entry": {"id": args[3]["id"]}}

  async def commit_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("commitEntry")(*args, **kwargs)
    return {"id": args[3]}

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    recorder("reverseEntry")(*args, **kwargs)
    if scenario.already_reversed and w.ids.get(str(args[3])) == scenario.already_reversed:
      raise EntryAlreadyReversedError()
    return {"id": next_entry(), "voucher_series": "H", "voucher_number": numbered}

  async def find_fiscal_period(_session: Any, _company: Any, day: str, *_: Any) -> str:
    return str(w.p2025 if str(day).startswith("2025") else w.seeded.fiscal_period_id)

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "create_draft_entry", create_draft_entry)
  # bookkeeping.delta.18 ports the two commit doors early with the service; until then the engine has no such names.
  monkeypatch.setattr(engine, "commit_accrual_installment", commit_accrual_installment, raising=False)
  monkeypatch.setattr(engine, "commit_accrual_dissolution", commit_accrual_dissolution, raising=False)
  monkeypatch.setattr(engine, "commit_entry", commit_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)


def _with_ids(value: Any, ids: dict[str, str]) -> Any:
  """`value` with this run's ids as the fixture's."""
  dumped = json.dumps(value, ensure_ascii=False)
  for real, recorded in ids.items():
    dumped = dumped.replace(real, recorded)
  return json.loads(dumped)


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[dict[str, Any]]:
  """Every engine call of each scenario in order ([the engine function, arity, ...args]) and the events recorded."""
  out: list[dict[str, Any]] = []
  for scenario in SCENARIOS:
    w = await seed_scenario(session, scenario)
    calls: list[list[Any]] = []
    with monkeypatch.context() as patched:
      patch_engine(patched, scenario, w, calls)
      with event_inserts((await session.connection()).sync_connection) as inserts:
        if scenario.fails:
          with pytest.raises(RuntimeError, match="Periodiseringen ändrades samtidigt: försök igen"):
            await scenario.run(w)
        else:
          await scenario.run(w)
    recorded = as_recorded(calls)
    ids = await fixture_ids(w)
    events = await events_of(session, event_ids({"calls": [c[1:] for c in recorded]}))
    out.append({"name": scenario.name, "calls": _with_ids(recorded, ids), "events": _with_ids(events, ids), "eventInserts": len(inserts)})
  return out


class TestAccrualScheduleServiceEngineInput:
  @behind_pin("files", "src/lib/bookkeeping/accruals/service.ts", "a month and the rest of a schedule are a draft committed with their rows")
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session)
    expected = [s for s in json.loads(FIXTURE.read_text(encoding="utf-8")) if not s["name"].startswith(NO_FUNCTION)]
    assert [{"name": r["name"], "calls": r["calls"]} for r in runs] == expected
    assert [r["eventInserts"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session)
    for run, off_run in zip(shadow, off, strict=True):
      assert [fn for fn, *_ in run["calls"]] == [fn for fn, *_ in off_run["calls"]], run["name"]
      links: list[str] = []
      for j, ((fn, *call), (_, *off_call)) in enumerate(zip(run["calls"], off_run["calls"], strict=True)):
        assert without_event_links(call) == off_call, f"{run['name']} #{j}"
        # A commit carries no link: the draft it commits was linked already.
        if fn not in LINKED_CALLS:
          assert event_links_of(call) == [], f"{run['name']} #{j}"
          continue
        [link] = event_links_of(call)
        assert UUID_RE.match(link["id"]), f"{run['name']} #{j}"
        assert (link["role"], link["onFailure"]) == ("reversal" if fn == "reverseEntry" else "produced", "log"), f"{run['name']} #{j}"
        links.append(link["id"])
      # One event per verifikat and per storno: each month posts on its own.
      assert len(set(links)) == len(links), run["name"]
      assert [e["id"] for e in run["events"]] == links, run["name"]
      assert run["eventInserts"] == len(links), run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session)
    assert [r["calls"] for r in refused] == [r["calls"] for r in off]
    assert [r["eventInserts"] for r in refused] == [len([c for c in r["calls"] if c[0] in LINKED_CALLS]) for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session)
    today = today_iso_stockholm()

    def by_name(start: str) -> list[dict[str, Any]]:
      return next(r["events"] for r in runs if r["name"].startswith(start))

    # A deferral is dated the month it belongs to: January's verifikat moved to the posting floor.
    prepaid = by_name("a förutbetald kostnad created")
    assert [e["occurred_on"] for e in prepaid] == ["2026-01-01", "2026-02-01", "2026-03-01"]
    matches(
      prepaid[0],
      {
        "kind": "ledger.accrual",
        "category": None,
        "subject_type": "supplier_invoice",
        "subject_id": SUPPLIER_INVOICE,
        "party_type": None,
        "currency": "SEK",
        "amount": 1000,
        "amount_sek": 1000,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert prepaid[0]["mapping_version"].startswith("se.accrual-schedule@")
    # An upplupen kostnad: the month's last day, its entry date.
    assert [e["occurred_on"] for e in by_name("an upplupen kostnad created")] == ["2025-11-30", "2025-12-31"]
    # A förutbetald intäkt names its customer invoice.
    matches(by_name("a förutbetald intäkt created")[0], {"subject_type": "invoice", "subject_id": INVOICE, "amount": 4000})
    # The rest dissolved now: the day of the decision, the whole rest.
    matches(
      by_name("the rest dissolved now in one verifikat"),
      [{"kind": "ledger.accrual", "occurred_on": "2026-06-10", "amount": 8000, "subject_id": INVOICE}],
    )
    # A month (or a set of months) another run took first: the draft's event, and no storno.
    assert [e["kind"] for e in by_name("the cron finds a month another run took first")] == ["ledger.accrual"]
    assert [e["kind"] for e in by_name("the rest dissolved now while the cron posted a month")] == ["ledger.accrual"]
    # The invoice credited: a storno per posted month, the credit a person's act, dated the day.
    credit = by_name("the invoice credited")
    assert len(credit) == 3
    for storno in credit:
      matches(
        storno,
        {
          "kind": "ledger.storno",
          "occurred_on": today,
          "subject_type": "supplier_invoice",
          "subject_id": SUPPLIER_INVOICE,
          "amount": None,
          "mapping_version": None,
          "evidence": {"link_basis": "user_created"},
        },
      )

    # The cron's commit actor makes a dissolution system_derived; inside an approval the event names the operation.
    cron = await run_with_actor(CommitActor("cron"), lambda: run_scenarios(monkeypatch, session))
    first = cron[0]["events"][0]
    matches(first, {"evidence": {"link_basis": "system_derived"}})
    actor = await scalar(session, "SELECT actor_type FROM business_events WHERE id = CAST(:id AS uuid)", id=first["id"])
    assert actor == "cron"
    staged = await run_in_operation_commit(OPERATION, lambda: run_scenarios(monkeypatch, session))
    matches(
      staged[0]["events"][0],
      {
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
