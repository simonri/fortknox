"""Port of tests/pg/posting-parity-payroll.pg.test.ts: the posting port, step 2c. Booking output does not change when the
payroll block moves onto the port.

Each producer is driven through its real door on a freshly seeded aktiebolag: book_paid_salary_run (a run of two
employees posting all four verifikat, a one-employee run inside a staged operation's approval, and a booking interrupted
after its first verifikat and booked again, which adopts what the first attempt posted), correct_salary_run (every
verifikat of a booked run reversed and a correction run drafted) and commit_vacation_year_close (the drift between the
computed semesterlöneskuld and the booked 2920/2940). Every verifikat a flow writes is dumped normalised together with
the salary runs and the vacation year closure, and compared with the committed fixture
(tests/fixtures/posting-parity-payroll.fixture.json), taken before these producers went through the port. With
POSTING_EVENTS=shadow the dump is the same, every run has one event linked to every live verifikat it posted, and a
corrected run's stornos share one ledger.storno event. A failed event or link write still posts under shadow; under
strict it stops a run before its first voucher number, a correction before its first storno and the semesterårsavslut
before its adjustment.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session. Amounts are
dumped through trim_scale (numeric '1000.0' and '1000' are the same amount). The refusing triggers stand from the start
and are switched on by a session setting, where the TS created and dropped them: one transaction holds both the DDL and
the postings. agent's commit scope (its TS body)
and reports' trial balance (in brief) stand in for as long as the owners' are stubs.
"""

import inspect
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.agent import commit_scope
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.reports import service as reports
from api.salary.book_run import book_paid_salary_run
from api.salary.correct_run import CorrectSalaryRunResult, correct_salary_run
from api.salary.semesterberedning import commit_vacation_year_close
from api.settings import settings
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-payroll.fixture.json"
USER = CommitActor(type="user")
STAGED = "agent_proposed_user_approved"
LIVE = ("draft", "posted", "reversed")
log = structlog.get_logger()

type Refusable = Literal["post", "business_events", "business_event_entries"]


@dataclass(frozen=True)
class Seed:
  """An aktiebolag with a tjänsteman and an arbetare, on the statutory April to March vacation year."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  tjansteman: UUID
  arbetare: UUID


@dataclass(frozen=True)
class Posted:
  """What a flow wrote, in writing order, and the salary runs it wrote them for."""

  entry_ids: list[str]
  run_ids: list[str]


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the verifikat it is linked to. `occurred_on`: 'today' for a
  correction, dated the day it is made. `subject` indexes the flow's run_ids, `entries` its entry_ids: every live
  verifikat linked to the event."""

  kind: str
  occurred_on: str
  entries: tuple[int, ...]
  amount: int | None = None
  party: Literal["arbetare"] | None = None
  subject: int | None = 0
  role: Literal["produced", "reversal"] = "produced"
  category: str | None = "expense.personnel"
  link_basis: str = "user_created"
  mapping_source: str | None = "se.salary-run"


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door."""

  name: str
  run: Callable[[Seed], Awaitable[Posted]]
  events: tuple[ExpectedEvent, ...]


@dataclass(frozen=True)
class RosterRow:
  employee_id: UUID
  monthly: int
  gross: int
  tax: int
  net: int
  avgifter: Decimal
  vacation: int
  vacation_avgifter: Decimal
  lines: tuple[dict[str, Any], ...]


def tjansteman_full(employee_id: UUID) -> RosterRow:
  """42 000 grundlön and a 5 000 bonus, a 3 000 löneväxling and a union fee; every voucher."""
  return RosterRow(
    employee_id,
    monthly=42000,
    gross=44000,
    tax=11000,
    net=32550,
    avgifter=Decimal("13824.8"),
    vacation=4800,
    vacation_avgifter=Decimal("1508.16"),
    lines=(
      {"item_type": "monthly_salary", "amount": 42000},
      {"item_type": "bonus", "amount": 5000},
      {"item_type": "gross_deduction_pension", "amount": -3000, "account_number": "7412", "is_gross_deduction": True},
      {"item_type": "net_deduction_union", "amount": -450, "is_net_deduction": True},
    ),
  )


def arbetare_plain(employee_id: UUID, *, vacation: bool = True) -> RosterRow:
  """A plain monthly salary, with semesteravsättning or without."""
  return RosterRow(
    employee_id,
    monthly=30000,
    gross=30000,
    tax=7000,
    net=23000,
    avgifter=Decimal(9426),
    vacation=3600 if vacation else 0,
    vacation_avgifter=Decimal("1131.12") if vacation else Decimal(0),
    lines=({"item_type": "monthly_salary", "amount": 30000},),
  )


async def insert_paid_run(seed: Seed, month: int, roster: list[RosterRow]) -> str:
  """A paid salary run as the approval and payment steps leave it, ready for the book door."""
  session, company_id = seed.session, seed.company_id
  run_id = await insert_salary_run(
    session,
    company_id,
    seed.user_id,
    period_month=month,
    payment_date=date(2026, month, 25),
    status="paid",
    voucher_series="L",
    total_gross=sum(r.gross for r in roster),
    total_tax=sum(r.tax for r in roster),
    total_net=sum(r.net for r in roster),
    total_avgifter=sum(r.avgifter for r in roster),
    total_vacation_accrual=sum(r.vacation for r in roster),
    calculation_params='{"slpRate": 0.2426}',
  )
  for row in roster:
    sre_id = await insert_run_employee(
      session,
      company_id,
      run_id,
      row.employee_id,
      monthly_salary=row.monthly,
      gross_salary=row.gross,
      taxable_income=row.gross,
      tax_withheld=row.tax,
      net_salary=row.net,
      avgifter_rate=Decimal("0.3142"),
      avgifter_amount=row.avgifter,
      avgifter_basis=row.gross,
      avgifter_category="standard",
      vacation_accrual=row.vacation,
      vacation_accrual_avgifter=row.vacation_avgifter,
      calculation_breakdown="{}",
    )
    for sort_order, line in enumerate(row.lines):
      await insert_row(
        session,
        "salary_line_items",
        {"salary_run_employee_id": sre_id, "company_id": company_id, "description": line["item_type"], "sort_order": sort_order, **line},
      )
  return str(run_id)


async def full_run(seed: Seed, month: int) -> str:
  return await insert_paid_run(seed, month, [tjansteman_full(seed.tjansteman), arbetare_plain(seed.arbetare)])


async def book(seed: Seed, run_id: str) -> list[str]:
  result = await book_paid_salary_run(seed.session, company_id=seed.company_id, user_id=seed.user_id, salary_run_id=run_id, log=log)
  assert result["ok"], result
  return [str(entry_id) for entry_id in result["data"]["entryIds"]]


async def correct(seed: Seed, run_id: str) -> CorrectSalaryRunResult:
  return await correct_salary_run(seed.session, company_id=seed.company_id, user_id=seed.user_id, run_id=run_id)


async def close_vacation_year(seed: Seed) -> dict[str, Any]:
  return await commit_vacation_year_close(seed.session, seed.company_id, seed.user_id, "2025-04-01", book_adjustment=True)


async def post_vacation_liability(seed: Seed) -> None:
  """A verifikat the semesterårsavslut books on top of: posted through the engine directly, never dumped."""
  lines = [("7290", 20000, 0), ("2920", 0, 20000), ("7519", 6284, 0), ("2940", 0, 6284)]
  input_ = {
    "fiscal_period_id": str(seed.fiscal_period_id),
    "entry_date": "2026-03-15",
    "description": "Semesterlöneskuld enligt tidigare system",
    "source_type": "manual",
    "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
  }
  await engine.create_journal_entry(seed.session, seed.company_id, seed.user_id, input_)


async def stornos_of(session: AsyncSession, entry_ids: list[str]) -> list[str]:
  found = await rows(
    session,
    """
    SELECT id::text AS id FROM journal_entries
     WHERE reverses_id = ANY(CAST(:ids AS uuid[])) AND status = 'posted' ORDER BY voucher_number
    """,
    ids=entry_ids,
  )
  return [row["id"] for row in found]


@asynccontextmanager
async def refusing(session: AsyncSession, what: Refusable, description: str = "%") -> AsyncIterator[None]:
  """The database refuses `what` (posting a draft, or an insert into the table) while the block runs; with `description`,
  a LIKE pattern, only for a verifikat with that text."""
  setting = text("SELECT set_config(:name, :value, false)")
  await session.execute(setting, {"name": f"pgtest.refuse_{what}", "value": description})
  try:
    yield
  finally:
    await session.execute(setting, {"name": f"pgtest.refuse_{what}", "value": ""})


async def _two_employees(seed: Seed) -> Posted:
  run_id = await full_run(seed, 6)
  return Posted(await book(seed, run_id), [run_id])


async def _staged(seed: Seed) -> Posted:
  run_id = await insert_paid_run(seed, 7, [arbetare_plain(seed.arbetare, vacation=False)])
  return Posted(await commit_scope.run_in_operation_commit(str(uuid4()), lambda: book(seed, run_id)), [run_id])


async def _interrupted(seed: Seed) -> Posted:
  run_id = await full_run(seed, 8)
  async with refusing(seed.session, "post", "Lön 2026-08: Arbetsgivaravgifter"):
    with pytest.raises(Exception, match="pg-test: posting refused"):
      await book(seed, run_id)
  # The stopped attempt left the salary verifikat posted and the run paid.
  left = await rows(seed.session, "SELECT description FROM journal_entries WHERE source_id = CAST(:r AS uuid) AND status = 'posted'", r=run_id)
  assert [row["description"] for row in left] == ["Lön 2026-08"]
  return Posted(await book(seed, run_id), [run_id])


async def _corrected(seed: Seed) -> Posted:
  run_id = await insert_paid_run(seed, 9, [arbetare_plain(seed.arbetare)])
  booked = await book(seed, run_id)
  corrected = await correct(seed, run_id)
  assert corrected.ok, corrected
  assert corrected.reversed_entry_ids == booked
  assert corrected.correction_run is not None
  stornos = await stornos_of(seed.session, booked)
  assert len(stornos) == len(booked)
  return Posted([*booked, *stornos], [run_id, str(corrected.correction_run["id"])])


async def _vacation_year(seed: Seed) -> Posted:
  await post_vacation_liability(seed)
  closed = await close_vacation_year(seed)
  assert closed["ok"], closed
  assert closed["data"]["adjustment_entry_id"] is not None
  return Posted([closed["data"]["adjustment_entry_id"]], [])


def salary_paid(occurred_on: str, amount: int, entries: tuple[int, ...], **changes: Any) -> ExpectedEvent:
  return replace(ExpectedEvent("payroll.salary_paid", occurred_on, entries, amount), **changes)


INTERRUPTED_FLOW = Flow(
  "payroll: a booking stopped after its first verifikat, booked again: the first is adopted, the rest posted",
  _interrupted,
  # One event for both attempts: the resumed booking links to the one the first recorded.
  (salary_paid("2026-08-25", 74000, (0, 1, 2, 3)),),
)
FLOWS = [
  Flow(
    "payroll: a salary run of two employees posts lön, arbetsgivaravgifter, semesteravsättning and pensionsavsättning",
    _two_employees,
    (salary_paid("2026-06-25", 74000, (0, 1, 2, 3)),),
  ),
  Flow(
    "payroll: a one-employee run approved from a staged operation posts lön and arbetsgivaravgifter",
    _staged,
    (salary_paid("2026-07-25", 30000, (0, 1), party="arbetare", link_basis=STAGED),),
  ),
  INTERRUPTED_FLOW,
  Flow(
    "payroll: a booked run corrected: every verifikat reversed and a correction run drafted",
    _corrected,
    (
      salary_paid("2026-09-25", 30000, (0, 1, 2), party="arbetare"),
      ExpectedEvent("ledger.storno", "today", (3, 4, 5), role="reversal", category=None, mapping_source=None),
    ),
  ),
  Flow(
    "payroll: semesterårsavslut books the drift between the computed semesterlöneskuld and the booked 2920 and 2940",
    _vacation_year,
    (ExpectedEvent("payroll.vacation_liability_adjusted", "2026-03-31", (0,), subject=None, mapping_source="se.vacation-year-close"),),
  ),
]


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


async def dump_entries(session: AsyncSession, company_id: UUID, entry_ids: list[str]) -> list[dict[str, Any]]:
  """The verifikat a flow wrote, normalised: no ids, no timestamps. Lines are compared as a set, in account, amount, text
  and dimension order, without sort_order: a salary verifikat lists its lines in the order the roster is read back. The
  exact line order of a known roster is pinned by test_salary_entries_engine_input.py."""
  return await rows(
    session,
    """
    SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description, je.source_type, je.status, je.notes,
           coalesce((
             SELECT jsonb_agg(jsonb_build_object(
                      'account_number', l.account_number,
                      'debit_amount', trim_scale(l.debit_amount)::text,
                      'credit_amount', trim_scale(l.credit_amount)::text,
                      'currency', l.currency,
                      'amount_in_currency', l.amount_in_currency::text,
                      'exchange_rate', l.exchange_rate::text,
                      'line_description', l.line_description,
                      'tax_code', l.tax_code,
                      'dimensions', l.dimensions,
                      'sort_order', NULL)
                    ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
               FROM journal_entry_lines l
              WHERE l.journal_entry_id = je.id
           ), '[]'::jsonb) AS lines
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number, je.entry_date, je.created_at
    """,
    c=company_id,
    ids=entry_ids,
  )


async def register_of(seed: Seed) -> dict[str, Any]:
  """The salary runs and the vacation year closure, which the doors write with the verifikat."""
  return {
    "runs": await rows(
      seed.session,
      """
      SELECT r.period_month, r.status, r.is_correction, c.period_month AS corrects_period_month,
             s.voucher_number AS salary_voucher, a.voucher_number AS avgifter_voucher,
             v.voucher_number AS vacation_voucher, p.voucher_number AS pension_voucher,
             r.booking_claim_id IS NULL AS claim_released
        FROM salary_runs r
        LEFT JOIN salary_runs c ON c.id = r.corrects_run_id
        LEFT JOIN journal_entries s ON s.id = r.salary_entry_id
        LEFT JOIN journal_entries a ON a.id = r.avgifter_entry_id
        LEFT JOIN journal_entries v ON v.id = r.vacation_entry_id
        LEFT JOIN journal_entries p ON p.id = r.pension_entry_id
       WHERE r.company_id = :c
       ORDER BY r.period_month, r.is_correction
      """,
      c=seed.company_id,
    ),
    "closures": await rows(
      seed.session,
      """
      SELECT c.vacation_year_start::text AS vacation_year_start, je.voucher_number AS adjustment_voucher
        FROM vacation_year_closures c
        LEFT JOIN journal_entries je ON je.id = c.adjustment_entry_id
       WHERE c.company_id = :c
      """,
      c=seed.company_id,
    ),
  }


@dataclass(frozen=True)
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  register: dict[str, Any]
  posted: list[Posted]

  @property
  def recorded(self) -> dict[str, Any]:
    return {"dumps": self.dumps, "register": self.register}


async def seed_all(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  await insert_row(
    session,
    "company_settings",
    {"user_id": s.user_id, "company_id": s.company_id, "entity_type": "aktiebolag", "salary_vacation_year_basis": "statutory_apr_mar"},
  )
  # Not a decryptable personnummer: the avgifter tier falls back to the standard rate.
  tjansteman, arbetare = [
    await insert_employee(
      session,
      s.company_id,
      s.user_id,
      first_name=first_name,
      employment_start=date(2024, 1, 1),
      personnel_category=category,
      monthly_salary=monthly,
      vacation_rule="procentregeln",
    )
    for first_name, category, monthly in (("Tea", "tjansteman", 42000), ("Arne", "arbetare", 30000))
  ]
  return Seed(session, s.user_id, s.company_id, s.fiscal_period_id, tjansteman, arbetare)


async def run_flows(session: AsyncSession) -> FlowRun:
  seed = await seed_all(session)
  dumps: list[dict[str, Any]] = []
  posted: list[Posted] = []
  for flow in FLOWS:
    result = await run_with_actor(USER, lambda flow=flow: flow.run(seed))
    entries = await dump_entries(session, seed.company_id, result.entry_ids)
    assert len(entries) == len(result.entry_ids), f"{flow.name}: one verifikat per posting"
    posted.append(result)
    dumps.append({"flow": flow.name, "entries": entries})
  return FlowRun(seed, dumps, await register_of(seed), posted)


async def links_of(seed: Seed, entry_ids: Iterable[str]) -> list[int]:
  counts = await link_counts(seed.session, seed.company_id)
  return [counts[entry_id] for entry_id in entry_ids]


async def events_of_run(session: AsyncSession, run_id: str) -> dict[str, tuple[int, int]]:
  """The events whose subject is the run, by kind: how many links each has, and how many to a posted verifikat."""
  found = await rows(
    session,
    """
    SELECT e.kind, count(l.journal_entry_id)::int AS links, count(*) FILTER (WHERE je.status IN ('posted', 'reversed'))::int AS live
      FROM business_events e
      LEFT JOIN business_event_entries l ON l.business_event_id = e.id
      LEFT JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE e.subject_id = CAST(:r AS uuid)
     GROUP BY e.id, e.kind
    """,
    r=run_id,
  )
  assert len({row["kind"] for row in found}) == len(found), found
  return {row["kind"]: (row["links"], row["live"]) for row in found}


async def run_entries(session: AsyncSession, run_id: str) -> dict[str, int]:
  """The run's verifikat by status, as the ledger holds them."""
  found = await rows(
    session,
    "SELECT status, count(*)::int AS n FROM journal_entries WHERE source_id = CAST(:r AS uuid) AND source_type = 'salary_payment' GROUP BY status",
    r=run_id,
  )
  return {row["status"]: row["n"] for row in found}


async def run_state(session: AsyncSession, run_id: str) -> tuple[str, bool]:
  """The run's status, and whether its booking claim is released."""
  [row] = await rows(session, "SELECT status, booking_claim_id IS NULL AS released FROM salary_runs WHERE id = CAST(:r AS uuid)", r=run_id)
  return row["status"], row["released"]


def _is_stub(fn: Callable[..., Any]) -> bool:
  return "raise PortStub(" in inspect.getsource(fn)


_committing: ContextVar[str | None] = ContextVar("committing", default=None)


async def run_in_operation_commit[T](operation_id: str, fn: Callable[[], Awaitable[T]], agent_reason: str | None = None) -> T:
  """commit-scope.ts runInOperationCommit, read back by committing_operation_id."""
  token = _committing.set(operation_id)
  try:
    return await fn()
  finally:
    _committing.reset(token)


async def generate_trial_balance(
  session: AsyncSession, company_id: Any, fiscal_period_id: str, *, closing_entry: str = "exclude", to_date: str | None = None
) -> dict[str, Any]:
  """trial-balance.ts in brief, for a first fiscal year without a closing entry: what is posted on each account to `to_date`."""
  found = await rows(
    session,
    """
    SELECT l.account_number, sum(l.debit_amount) AS closing_debit, sum(l.credit_amount) AS closing_credit
      FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
     WHERE e.company_id = :c AND e.fiscal_period_id = CAST(:p AS uuid) AND e.status IN ('posted', 'reversed')
       AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
     GROUP BY l.account_number
    """,
    c=company_id,
    p=str(fiscal_period_id),
    to_date=None if to_date is None else date.fromisoformat(to_date),
  )
  return {"rows": [{**row, "closing_debit": float(row["closing_debit"]), "closing_credit": float(row["closing_credit"])} for row in found]}


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The test's session with the refusing triggers (`refusing` switches them on) and the owners still stubbed in place."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_payroll_refuse_post() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.status = 'posted' AND OLD.status = 'draft' AND NEW.description LIKE current_setting('pgtest.refuse_post', true) THEN
          RAISE EXCEPTION 'pg-test: posting refused';
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_payroll_refuse_insert() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE refused text := coalesce(current_setting('pgtest.refuse_' || TG_TABLE_NAME, true), '');
      BEGIN
        IF refused = '%' OR (refused <> '' AND EXISTS (
          SELECT 1 FROM journal_entries je WHERE je.id = (to_jsonb(NEW) ->> 'journal_entry_id')\\:\\:uuid AND je.description LIKE refused
        )) THEN
          RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  for when, table, fn in (("UPDATE", "journal_entries", "post"), ("INSERT", "business_events", "insert"), ("INSERT", "business_event_entries", "insert")):
    await session.execute(text(f"CREATE TRIGGER pg_test_payroll_refuse BEFORE {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_payroll_refuse_{fn}()"))

  if _is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "run_in_operation_commit", run_in_operation_commit)
    monkeypatch.setattr(commit_scope, "committing_operation_id", _committing.get)
  if _is_stub(reports.generate_trial_balance):
    monkeypatch.setattr(reports, "generate_trial_balance", generate_trial_balance)
  return session


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityPayroll:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(db)).recorded == fixture()

  async def test_off_writes_no_business_event(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    company_id = (await run_flows(db)).seed.company_id
    assert await event_links(db, company_id) == []
    assert not any((await link_counts(db, company_id)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_one_event_per_run_to_every_verifikat_of_it(
    self, db: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(db)
    posting_events("shadow")
    shadow = await run_flows(db)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    seed = shadow.seed
    flow_entries = {entry_id for posted in shadow.posted for entry_id in posted.entry_ids}
    # Every live verifikat the moved producers wrote has exactly one link; the setup verifikat has none.
    live = await rows(db, "SELECT id::text AS id FROM journal_entries WHERE company_id = :c AND status = ANY(:live)", c=seed.company_id, live=list(LIVE))
    counts = await link_counts(db, seed.company_id)
    assert {row["id"]: counts[row["id"]] for row in live} == {row["id"]: int(row["id"] in flow_entries) for row in live}

    links = await event_links(db, seed.company_id)
    assert len({link["id"] for link in links}) == sum(len(flow.events) for flow in FLOWS)
    today = await scalar(db, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    operations: set[str] = set()
    for flow, posted in zip(FLOWS, shadow.posted, strict=True):
      for expected in flow.events:
        label = f"{flow.name}: {expected.kind}"
        wanted = {posted.entry_ids[i] for i in expected.entries}
        # ONE event for every verifikat of the act.
        [owner] = {link["id"] for link in links if link["journal_entry_id"] in wanted}
        own = [link for link in links if link["id"] == owner]
        assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == wanted, label
        assert {link["role"] for link in own} == {expected.role}, label
        event = own[0]
        party_id = str(seed.arbetare) if expected.party else None
        fields = {
          "kind": expected.kind,
          "category": expected.category,
          "occurred_on": today if expected.occurred_on == "today" else expected.occurred_on,
          "subject_type": None if expected.subject is None else "salary_run",
          "subject_id": None if expected.subject is None else posted.run_ids[expected.subject],
          "party_type": "employee" if party_id else None,
          "party_id": party_id,
          "currency": None if expected.amount is None else "SEK",
          "amount": expected.amount,
          "amount_sek": expected.amount,
          "tax_amounts": [],
          "jurisdiction": "SE",
          "actor_type": "user",
        }
        assert {key: event[key] for key in fields} == fields, label
        assert event["evidence"]["link_basis"] == expected.link_basis, label
        # References only: no employee in the evidence.
        evidence = json.dumps(event["evidence"])
        assert str(seed.tjansteman) not in evidence
        assert str(seed.arbetare) not in evidence
        if expected.mapping_source:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        else:
          assert event["mapping_version"] is None, label
        operation_id = event["pending_operation_id"]
        if expected.link_basis == STAGED:
          assert re.fullmatch(r"[0-9a-f-]{36}", operation_id or ""), label
          assert event["evidence"]["link_evidence"] == {"pending_operation_id": operation_id}, label
          operations.add(operation_id)
        else:
          assert operation_id is None, label
    assert len(operations) == 1

    # The interrupted booking: the first attempt's drafts that never posted are cancelled and keep their links; the run
    # still has ONE event.
    interrupted = shadow.posted[FLOWS.index(INTERRUPTED_FLOW)]
    assert await events_of_run(db, interrupted.run_ids[0]) == {"payroll.salary_paid": (7, 4)}

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, db: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(db, posting_events))

  async def _failed_event_and_link_writes(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    seed = await seed_all(db)
    months = iter(range(1, 13))

    async def drawn_numbers(of: Seed = seed) -> int:
      return await last_voucher_number(db, of.company_id)

    tables: tuple[Refusable, ...] = ("business_events", "business_event_entries")
    for table in tables:
      async with refusing(db, table):
        # Shadow: the run and its correction post, without the event (or its links).
        posting_events("shadow")
        before = await drawn_numbers()
        run_id = await full_run(seed, next(months))
        booked = await book(seed, run_id)
        assert await links_of(seed, booked) == [0] * 4
        corrected = await correct(seed, run_id)
        assert corrected.ok, corrected
        assert await links_of(seed, await stornos_of(db, booked)) == [0] * 4
        assert await drawn_numbers() == before + 8

        # Strict: the run stops before its first voucher number and stays paid with its claim released; a correction
        # stops before its first storno.
        posting_events("strict")
        drawn = await drawn_numbers()
        refused_run = await full_run(seed, next(months))
        with pytest.raises(Exception, match="link_business_event|record_business_event|refused"):
          await book(seed, refused_run)
        assert await run_state(db, refused_run) == ("paid", True)
        assert (await run_entries(db, refused_run)).get("posted", 0) == 0
        assert await drawn_numbers() == drawn
        posting_events("shadow")
        booked_run = await full_run(seed, next(months))
        booked = await book(seed, booked_run)
        posting_events("strict")
        assert await drawn_numbers() == drawn + 4
        refused = await correct(seed, booked_run)
        assert (refused.ok, refused.code) == (False, "REVERSAL_FAILED")
        assert (refused.details["entry_id"], refused.details["reversed_entry_ids"]) == (booked[0], [])
        assert await stornos_of(db, booked) == []
        assert (await run_state(db, booked_run))[0] == "booked"
        assert await drawn_numbers() == drawn + 4

    # A link refused on a LATER voucher of the set (the third of four): strict stops the whole run before any number,
    # since every link is written while the set is drafted; shadow then posts it with that one link missing, and the event
    # is the one the strict attempt recorded (the run's key).
    async with refusing(db, "business_event_entries", "%: Semesteravsättning"):
      posting_events("strict")
      drawn = await drawn_numbers()
      run_id = await full_run(seed, next(months))
      with pytest.raises(Exception, match="link_business_event|refused"):
        await book(seed, run_id)
      assert await drawn_numbers() == drawn
      # Drafts 1 and 2 cancelled by the set, draft 3 by the engine; 4 never drafted.
      assert await run_entries(db, run_id) == {"cancelled": 3}
      assert await run_state(db, run_id) == ("paid", True)
      assert await events_of_run(db, run_id) == {"payroll.salary_paid": (2, 0)}

      posting_events("shadow")
      booked = await book(seed, run_id)
      assert await links_of(seed, booked) == [1, 1, 0, 1]
      assert await events_of_run(db, run_id) == {"payroll.salary_paid": (5, 3)}
      assert await drawn_numbers() == drawn + 4

    # A link refused on a later storno (the avgifter one): the storno before it stays posted (each storno is its own
    # verifikat, as before the port), the refused one draws no number, and the next call goes on, every storno linked to
    # the one event of the run's correction.
    posting_events("strict")
    run_id = await full_run(seed, next(months))
    booked = await book(seed, run_id)
    async with refusing(db, "business_event_entries", "Makulering: %: Arbetsgivaravgifter"):
      drawn = await drawn_numbers()
      stopped = await correct(seed, run_id)
      assert (stopped.ok, stopped.code) == (False, "REVERSAL_FAILED")
      assert stopped.details == {"entry_id": booked[1], "reversed_entry_ids": [booked[0]], "remaining_entry_ids": booked[2:]}
      assert await drawn_numbers() == drawn + 1
    resumed = await correct(seed, run_id)
    assert resumed.ok, resumed
    assert len(await stornos_of(db, booked)) == 4
    assert await drawn_numbers() == drawn + 4
    # The run's own event, and ONE storno event linked to every storno (the refused link was never written).
    assert await events_of_run(db, run_id) == {"payroll.salary_paid": (4, 4), "ledger.storno": (4, 4)}

    # The semesterårsavslut: shadow posts the adjustment without its event; strict (on a second company, one close per
    # vacation year) books none.
    for mode in ("shadow", "strict"):
      target = seed if mode == "shadow" else await seed_all(db)
      await post_vacation_liability(target)
      async with refusing(db, "business_events"):
        posting_events(mode)
        drawn = await drawn_numbers(target)
        closed = await close_vacation_year(target)
        if mode == "shadow":
          assert closed["ok"], closed
          assert await links_of(target, [closed["data"]["adjustment_entry_id"]]) == [0]
          assert await drawn_numbers(target) == drawn + 1
        else:
          assert (closed["ok"], closed.get("code")) == (False, "VACATION_CLOSE_ADJUSTMENT_FAILED")
          assert await drawn_numbers(target) == drawn

    # With nothing refused, strict posts a whole run with its event, the next numbers in the series: none of the refusals
    # above left a gap.
    posting_events("strict")
    before = await drawn_numbers()
    booked = await book(seed, await full_run(seed, next(months)))
    assert await drawn_numbers() == before + 4
    assert await links_of(seed, booked) == [1] * 4
    for series in ("L", "K"):
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, series) == [], series
