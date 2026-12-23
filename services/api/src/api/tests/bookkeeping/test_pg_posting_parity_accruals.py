"""Port of tests/pg/posting-parity-accruals.pg.test.ts: the posting port, step 2g. Booking output does not change when
the periodiseringar (the accrual schedules' monthly dissolutions, their stornos and the year-end wizard's
periodiseringar) move onto the port.

Each producer is driven through its real door on a freshly seeded aktiebolag: create_accrual_schedule,
post_due_installments as the daily cron runs it, dissolve_schedule_now, cancel_schedules_for_source and the year-end
wizard's POST .../accruals. Every verifikat a flow writes is dumped normalised together with the schedules and their
installments, and compared with the committed fixture (tests/fixtures/posting-parity-accruals.fixture.json), taken
before these producers went through the port. With POSTING_EVENTS=shadow the dump is the same and every verifikat has
exactly one event linked; a failed event or link write still posts under shadow and stops the posting before a voucher
number is drawn under strict.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session. The route
runs over HTTP as the signed-in owner. closing's periodisering calculators are their TS bodies
(test_accruals_route_engine_input.py) for as long as closing's own are stubs. Amounts are dumped through trim_scale
(numeric '1000.0' and '1000' are the same amount), and the schedules are listed in the order the flows made them, which
the TS read from created_at: one transaction has one now().
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping.accruals_service import (
  AccrualScheduleSpec,
  CancelSchedulesResult,
  cancel_schedules_for_source,
  create_accrual_schedule,
  dissolve_schedule_now,
  post_due_installments,
)
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.closing import service as closing
from api.common.db import DBContext, set_session_context
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.test_accruals_route_engine_input import propose_audit_fee, propose_manual_accrued, propose_manual_prepaid, propose_revenue_deferral
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, scalar, set_active_company
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-accruals.fixture.json"
USER = CommitActor(type="user")
CRON = CommitActor(type="cron")


@dataclass
class World:
  """The doors' surroundings: the test's transaction and the signed-in owner's client."""

  session: AsyncSession
  client: httpx.AsyncClient
  user_id: UUID


@dataclass
class Seed:
  """An aktiebolag with 2025 and 2026 open, a supplier invoice paid in advance for 2026's insurance, one for electricity
  used in November and December 2025, and a customer invoice paid in advance for six months of service."""

  world: World
  company_id: UUID
  y2025: UUID
  y2026: UUID
  insurance: str
  electricity: str
  service: str
  schedules: dict[str, str] = field(default_factory=dict)

  @property
  def session(self) -> AsyncSession:
    return self.world.session

  @property
  def user_id(self) -> UUID:
    return self.world.user_id


@dataclass
class Flow:
  """One scripted booking through a real door. `stornos_unordered`: the door reverses several verifikat in an order the
  database does not fix."""

  name: str
  run: Callable[[Seed], Awaitable[None]]
  stornos_unordered: bool = False


async def as_actor[T](actor: CommitActor, fn: Callable[[], Awaitable[T]]) -> T:
  return await run_with_actor(actor, fn)


def insurance_spec(seed: Seed) -> AccrualScheduleSpec:
  return AccrualScheduleSpec(
    direction="expense",
    supplier_invoice_id=seed.insurance,
    balance_account="1710",
    target_account="6310",
    total_amount_sek=12000,
    period_start="2026-01-01",
    period_end="2026-12-31",
    description="Företagsförsäkring 2026",
  )


async def create(seed: Seed, name: str, spec: AccrualScheduleSpec, *, floor: str, today: str) -> None:
  schedule = await create_accrual_schedule(seed.session, seed.company_id, seed.user_id, spec, posting_floor_date=floor, today=today)
  seed.schedules[name] = schedule["id"]


async def _insurance(seed: Seed) -> None:
  await create(seed, "insurance", insurance_spec(seed), floor="2026-01-15", today="2026-03-10")


async def _electricity(seed: Seed) -> None:
  spec = AccrualScheduleSpec(
    direction="expense",
    supplier_invoice_id=seed.electricity,
    balance_account="2990",
    target_account="5310",
    total_amount_sek=4000,
    period_start="2025-11-01",
    period_end="2025-12-31",
    description="El november och december 2025",
  )
  await create(seed, "electricity", spec, floor="2026-01-10", today="2026-01-12")


async def _cron(seed: Seed) -> None:
  result = await as_actor(CRON, lambda: post_due_installments(seed.session, seed.company_id, today="2026-05-05"))
  assert (result.posted, result.failed, result.skipped) == (2, 0, 0), result


async def _service(seed: Seed) -> None:
  spec = AccrualScheduleSpec(
    direction="revenue",
    invoice_id=seed.service,
    balance_account="2970",
    target_account="3001",
    total_amount_sek=24000,
    period_start="2026-02-01",
    period_end="2026-07-31",
    description="Supportavtal februari till juli 2026",
  )
  await create(seed, "service", spec, floor="2026-02-01", today="2026-05-05")


async def _dissolve(seed: Seed) -> None:
  result = await dissolve_schedule_now(seed.session, seed.company_id, seed.user_id, seed.schedules["service"], today="2026-06-10")
  assert result.amount == 8000


async def _credit(seed: Seed) -> None:
  result = await cancel_schedules_for_source(seed.session, seed.company_id, seed.user_id, supplier_invoice_id=seed.insurance, reversal_date="2026-06-15")
  assert result == CancelSchedulesResult(cancelled_schedules=1, reversed_entries=5, failed_reversals=0)


async def _year_end(seed: Seed) -> None:
  items = [
    {"kind": "audit_fee", "amount": 15000},
    {"kind": "manual_prepaid_expense", "amount": 6000, "expense_account": "5010", "prepaid_account": "1710", "description": "Hyra januari 2026"},
    {"kind": "manual_accrued_expense", "amount": 3000, "expense_account": "6212", "accrued_account": "2990", "description": "Telefoni december"},
    {"kind": "deferred_revenue", "amount": 2000, "revenue_account": "3001", "deferred_account": "2970", "description": "Förskott kurs"},
  ]
  try:
    response = await seed.world.client.post(f"/bookkeeping/fiscal-periods/{seed.y2025}/accruals", json={"items": items})
  finally:
    # The request put its user and company on the shared session; the other doors run as a trusted backend.
    await set_session_context(seed.session, DBContext())
  assert response.status_code == 200, response.text
  assert len(response.json()["data"]["created"]) == 4


INSURANCE_FLOW = Flow("accruals: a förutbetald kostnad from a supplier invoice, the months already begun posted at once", _insurance)
# One schedule has months due: the cron reads them in month order only, so two schedules' months of the same month would
# take their numbers in an order the database does not fix.
CRON_FLOW = Flow("accruals: the daily cron posts the months begun since", _cron)
SERVICE_FLOW = Flow("accruals: a förutbetald intäkt from a customer invoice, the months already begun posted at once", _service)
DISSOLVE_FLOW = Flow("accruals: the rest of the förutbetald intäkt dissolved now, in one verifikat", _dissolve)
CREDIT_FLOW = Flow("accruals: the supplier invoice credited, every posted dissolution stornoed on the credit date", _credit, stornos_unordered=True)
YEAR_END_FLOW = Flow("year-end accruals: periodiseringar at balansdagen from the year-end wizard", _year_end)

FLOWS = [
  INSURANCE_FLOW,
  Flow("accruals: an upplupen kostnad for the months before its invoice, each on the month's last day", _electricity),
  CRON_FLOW,
  SERVICE_FLOW,
  DISSOLVE_FLOW,
  CREDIT_FLOW,
  YEAR_END_FLOW,
]


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records, for the verifikat of a flow with this description. `entry_status`: the
  verifikat's status at the end (the insurance months are stornoed when their invoice is credited)."""

  entry: str
  kind: str
  occurred_on: str
  subject_type: str
  subject: Callable[[Seed], str]
  amount: int | None
  mapping_source: str | None
  role: Literal["produced", "reversal"] = "produced"
  link_basis: str = "user_created"
  actor: Literal["user", "cron"] = "user"
  entry_status: str = "posted"


def dissolution(entry: str, occurred_on: str, subject_type: str, subject: Callable[[Seed], str], amount: int) -> ExpectedEvent:
  return ExpectedEvent(entry, "ledger.accrual", occurred_on, subject_type, subject, amount, "se.accrual-schedule")


def insurance_text(month: str) -> str:
  return f"Periodisering 2026-{month}: Företagsförsäkring 2026"


def insurance_month(month: str) -> ExpectedEvent:
  """A deferral is dated the month it belongs to: January's verifikat moved to the posting floor. Stornoed by the credit flow."""
  event = dissolution(insurance_text(month), f"2026-{month}-01", "supplier_invoice", lambda seed: seed.insurance, 1000)
  return replace(event, entry_status="reversed")


def service_event(entry: str, occurred_on: str, amount: int) -> ExpectedEvent:
  return dissolution(entry, occurred_on, "invoice", lambda seed: seed.service, amount)


def year_end_accrual(label: str, amount: int) -> ExpectedEvent:
  return ExpectedEvent(
    f"Periodisering: {label} (vänds 2026-01-01)",
    "ledger.accrual",
    "2025-12-31",
    "fiscal_period",
    lambda seed: str(seed.y2025),
    amount,
    "se.year-end-accruals",
  )


# The events of each flow's verifikat, in FLOWS order.
EXPECTED: list[list[ExpectedEvent]] = [
  [insurance_month(m) for m in ("01", "02", "03")],
  [
    dissolution("Periodisering 2025-11: El november och december 2025", "2025-11-30", "supplier_invoice", lambda seed: seed.electricity, 2000),
    dissolution("Periodisering 2025-12: El november och december 2025", "2025-12-31", "supplier_invoice", lambda seed: seed.electricity, 2000),
  ],
  [replace(insurance_month(m), actor="cron", link_basis="system_derived") for m in ("04", "05")],
  [service_event(f"Periodisering 2026-{m}: Supportavtal februari till juli 2026", f"2026-{m}-01", 4000) for m in ("02", "03", "04", "05")],
  [service_event("Periodisering, slutupplösning: Supportavtal februari till juli 2026", "2026-06-10", 8000)],
  [
    ExpectedEvent(f"Makulering: {insurance_text(m)}", "ledger.storno", "today", "supplier_invoice", lambda seed: seed.insurance, None, None, role="reversal")
    for m in ("01", "02", "03", "04", "05")
  ],
  [
    year_end_accrual("Beräknat arvode för revision", 15000),
    year_end_accrual("Förutbetald kostnad: Hyra januari 2026", 6000),
    year_end_accrual("Upplupen kostnad: Telefoni december", 3000),
    year_end_accrual("Förutbetald intäkt: Förskott kurs", 2000),
  ],
]
VERIFIKAT = sum(len(events) for events in EXPECTED)


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


async def seed_all(world: World) -> Seed:
  """The books the schedules dissolve from: each invoice's own verifikat on its interim account, posted through the engine
  directly and never dumped."""
  session, user_id = world.session, world.user_id
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await set_active_company(session, user_id, company_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered)
      VALUES (:u, :c, 'aktiebolag', 'accrual', true)
    """),
    {"u": user_id, "c": company_id},
  )
  y2025 = await insert_fiscal_period(session, user_id, company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  y2026 = await insert_fiscal_period(session, user_id, company_id)
  owner = {"u": user_id, "c": company_id}

  supplier = uuid4()
  await session.execute(text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Försäkrings AB')"), {"id": supplier, **owner})

  async def supplier_invoice(number: str, day: str, subtotal: int, vat: int) -> str:
    invoice_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date,
                                       due_date, status, currency, subtotal, vat_amount, total, remaining_amount)
        VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, :day, :day, 'registered', 'SEK', :subtotal, :vat, :total, :total)
      """),
      {"id": invoice_id, **owner, "s": supplier, "number": number, "day": date.fromisoformat(day), "subtotal": subtotal, "vat": vat, "total": subtotal + vat},
    )
    return str(invoice_id)

  insurance = await supplier_invoice("FÖR-2026", "2026-01-15", 12000, 3000)
  electricity = await supplier_invoice("EL-2512", "2026-01-10", 4000, 1000)
  customer, service = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer, **owner},
  )
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency,
                            subtotal, vat_amount, total, vat_treatment, document_type)
      VALUES (:id, :u, :c, :customer, 'F-100', '2026-02-01', '2026-03-01', 'sent', 'SEK', 24000, 6000, 30000, 'standard_25', 'invoice')
    """),
    {"id": service, **owner, "customer": customer},
  )

  async def post_setup_entry(entry_date: str, description: str, lines: list[tuple[str, int, int]]) -> None:
    input_ = {
      "fiscal_period_id": str(y2026),
      "entry_date": entry_date,
      "description": description,
      "source_type": "manual",
      "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
    }
    await as_actor(USER, lambda: engine.create_journal_entry(session, company_id, user_id, input_))

  await post_setup_entry("2026-01-15", "Leverantörsfaktura FÖR-2026", [("1710", 12000, 0), ("2641", 3000, 0), ("2440", 0, 15000)])
  await post_setup_entry("2026-01-10", "Leverantörsfaktura EL-2512", [("2990", 4000, 0), ("2641", 1000, 0), ("2440", 0, 5000)])
  await post_setup_entry("2026-02-01", "Kundfaktura F-100", [("1510", 30000, 0), ("2970", 0, 24000), ("2611", 0, 6000)])
  return Seed(world, company_id, y2025, y2026, insurance, electricity, str(service))


# The verifikat a flow wrote, in series and number order, normalised: no ids, no timestamps; a storno names the voucher it
# reverses. Lines are compared as a set, in account, amount, text and dimension order.
DUMP_SQL = """
  SELECT je.id::text AS id, je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
         je.source_type, je.status, je.notes, r.voucher_series || r.voucher_number AS reverses,
         coalesce((
           SELECT jsonb_agg(jsonb_build_object(
                    'account_number', l.account_number,
                    'debit_amount', trim_scale(l.debit_amount)::text,
                    'credit_amount', trim_scale(l.credit_amount)::text,
                    'line_description', l.line_description,
                    'dimensions', l.dimensions)
                  ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
    LEFT JOIN journal_entries r ON r.id = je.reverses_id
   WHERE je.company_id = :c AND NOT je.id = ANY(CAST(:before AS uuid[]))
   ORDER BY je.voucher_series, je.voucher_number NULLS LAST, je.entry_date, je.created_at
"""


async def register_of(seed: Seed) -> dict[str, Any]:
  """The schedules and their installments, which the doors write with the verifikat."""
  made = list(seed.schedules.values())
  return {
    "schedules": await rows(
      seed.session,
      """
      SELECT s.direction, s.balance_account, s.target_account, s.total_amount::text AS total_amount, s.months, s.status,
             s.posting_floor_date::text AS posting_floor_date, s.description
        FROM accrual_schedules s
       WHERE s.company_id = :c
       ORDER BY array_position(CAST(:made AS uuid[]), s.id)
      """,
      c=seed.company_id,
      made=made,
    ),
    "installments": await rows(
      seed.session,
      """
      SELECT s.description AS schedule, i.period_month::text AS period_month, i.amount::text AS amount, i.status,
             je.voucher_series || je.voucher_number AS voucher, i.last_error
        FROM accrual_schedule_installments i
        JOIN accrual_schedules s ON s.id = i.schedule_id
        LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
       WHERE i.company_id = :c
       ORDER BY array_position(CAST(:made AS uuid[]), s.id), i.period_month
      """,
      c=seed.company_id,
      made=made,
    ),
  }


@dataclass
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  register: dict[str, Any]
  # Per flow: the verifikat it wrote, by description.
  posted: list[dict[str, str]]

  @property
  def recorded(self) -> dict[str, Any]:
    return {"dumps": self.dumps, "register": self.register}


async def run_flow(seed: Seed, flow: Flow) -> None:
  await as_actor(USER, lambda: flow.run(seed))


async def run_flows(world: World) -> FlowRun:
  seed = await seed_all(world)
  dumps: list[dict[str, Any]] = []
  posted: list[dict[str, str]] = []
  for flow in FLOWS:
    before = [row["id"] for row in await rows(world.session, "SELECT id::text AS id FROM journal_entries WHERE company_id = :c", c=seed.company_id)]
    await run_flow(seed, flow)
    entries = await rows(world.session, DUMP_SQL, c=seed.company_id, before=before)
    assert entries, f"{flow.name}: the flow wrote a verifikat"
    ids = [entry.pop("id") for entry in entries]
    posted.append({entry["description"]: entry_id for entry, entry_id in zip(entries, ids, strict=True)})
    assert len(posted[-1]) == len(entries), flow.name
    if flow.stornos_unordered:
      # The numbers drawn, in order, while each storno is listed by what it reverses without its own number.
      by_text = sorted(entries, key=lambda entry: entry["description"])
      numbers = [entry["voucher_number"] for entry in entries]
      dumps.append({"flow": flow.name, "entries": [{**entry, "voucher_number": None} for entry in by_text], "voucherNumbers": numbers})
    else:
      dumps.append({"flow": flow.name, "entries": entries})
  return FlowRun(seed, dumps, await register_of(seed), posted)


async def event_links(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every event of the company, once per link, with the status of the verifikat each link points at."""
  return await rows(
    session,
    """
    SELECT e.id::text AS id, e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type, e.subject_id::text AS subject_id,
           e.party_type, e.party_id::text AS party_id, e.currency, e.amount, e.amount_sek, e.tax_amounts, e.evidence,
           e.pending_operation_id::text AS pending_operation_id, e.actor_type, e.mapping_version, e.jurisdiction,
           l.role, l.journal_entry_id::text AS journal_entry_id, je.status AS entry_status
      FROM business_events e
      LEFT JOIN business_event_entries l ON l.business_event_id = e.id
      LEFT JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE e.company_id = :c
    """,
    c=company_id,
  )


async def link_counts(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  """Every verifikat of the company with how many event links it has."""
  found = await rows(
    session,
    """
    SELECT je.id::text AS id, (SELECT count(*)::int FROM business_event_entries l WHERE l.journal_entry_id = je.id) AS links
      FROM journal_entries je WHERE je.company_id = :c
    """,
    c=company_id,
  )
  return {row["id"]: row["links"] for row in found}


async def last_voucher_number(session: AsyncSession, company_id: UUID) -> int:
  """How many voucher numbers the company has drawn, over every series and year."""
  return await scalar(session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=company_id)


async def installments_of(session: AsyncSession, schedule_id: str) -> list[dict[str, Any]]:
  return await rows(
    session,
    """
    SELECT period_month::text AS period_month, status, last_error FROM accrual_schedule_installments
     WHERE schedule_id = CAST(:s AS uuid) ORDER BY period_month
    """,
    s=schedule_id,
  )


async def fail_inserts(session: AsyncSession, table: Literal["business_events", "business_event_entries"]) -> Callable[[], Awaitable[None]]:
  """A trigger that refuses every insert into `table`, for the failure paths."""
  fn = f"pg_test_accruals_fail_{table}"
  await session.execute(
    text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME; END; $$")
  )
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))

  async def restore() -> None:
    await session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION {fn}()"))

  return restore


async def expect_no_voucher_gaps(session: AsyncSession, company_id: UUID) -> None:
  series = await rows(
    session,
    "SELECT DISTINCT fiscal_period_id, voucher_series FROM journal_entries WHERE company_id = :c AND voucher_series IS NOT NULL",
    c=company_id,
  )
  assert series
  for row in series:
    assert await detect_voucher_gaps(session, company_id, row["fiscal_period_id"], row["voucher_series"]) == [], row


async def refuses(seed: Seed, flow: Flow, match: str) -> None:
  """The flow fails (the TS asserted only that it rejects). What it leaves behind stays, as after the TS's own statements."""
  with pytest.raises(Exception, match=match):
    await run_flow(seed, flow)


@pytest.fixture
def world(session: AsyncSession, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  for body in (propose_audit_fee, propose_manual_prepaid, propose_manual_accrued, propose_revenue_deferral):
    fake_while_stubbed(monkeypatch, closing, body.__name__, body, {})
  return World(session, client, user.id)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityAccruals:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, world: World, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(world)).recorded == fixture()

  async def test_off_writes_no_business_event(self, world: World, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    company_id = (await run_flows(world)).seed.company_id
    assert await event_links(world.session, company_id) == []
    assert not any((await link_counts(world.session, company_id)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_one_of_them(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(world)
    posting_events("shadow")
    shadow = await run_flows(world)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    company_id = shadow.seed.company_id
    flow_entries = {entry_id for posted in shadow.posted for entry_id in posted.values()}
    assert len(flow_entries) == VERIFIKAT
    # Every verifikat the moved producers wrote has its event; the ones the flows book on top of have none.
    counts = await link_counts(world.session, company_id)
    assert counts == {entry_id: int(entry_id in flow_entries) for entry_id in counts}

    links = await event_links(world.session, company_id)
    # One event per verifikat: each month posts on its own.
    assert len({link["id"] for link in links}) == len(flow_entries)
    today = await scalar(world.session, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    for flow, posted, expected_events in zip(FLOWS, shadow.posted, EXPECTED, strict=True):
      assert sorted(posted) == sorted(e.entry for e in expected_events), flow.name
      for expected in expected_events:
        label = f"{flow.name}: {expected.entry}"
        [event] = [link for link in links if link["journal_entry_id"] == posted[expected.entry]]
        mapping_version = event["mapping_version"]
        assert {k: v for k, v in event.items() if k not in ("id", "journal_entry_id", "mapping_version")} == {
          "kind": expected.kind,
          "role": expected.role,
          "category": None,
          "occurred_on": today if expected.occurred_on == "today" else expected.occurred_on,
          "subject_type": expected.subject_type,
          "subject_id": expected.subject(shadow.seed),
          "party_type": None,
          "party_id": None,
          "currency": None if expected.amount is None else "SEK",
          "amount": expected.amount,
          "amount_sek": expected.amount,
          "tax_amounts": [],
          "evidence": {"link_basis": expected.link_basis},
          "pending_operation_id": None,
          "jurisdiction": "SE",
          "actor_type": expected.actor,
          "entry_status": expected.entry_status,
        }, label
        if expected.mapping_source:
          assert (mapping_version or "").startswith(f"{expected.mapping_source}@"), f"{label}: {mapping_version}"
        else:
          assert mapping_version is None, label

  async def test_a_month_whose_row_cannot_be_marked_posted_posts_and_stornoes_nothing_and_draws_no_number(
    self, world: World, posting_events: Callable[[str], None]
  ) -> None:
    session = world.session
    posting_events("shadow")
    seed = await seed_all(world)
    await as_actor(USER, lambda: create(seed, "insurance", insurance_spec(seed), floor="2026-01-15", today="2026-01-20"))
    schedule_id = seed.schedules["insurance"]
    # February's pending to posted does not take (the update matches nothing).
    await session.execute(
      text(f"""
        CREATE FUNCTION pg_test_accruals_claimed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.schedule_id = '{UUID(schedule_id)}'::uuid AND NEW.period_month = DATE '2026-02-01' AND NEW.status = 'posted' THEN RETURN NULL; END IF;
          RETURN NEW;
        END; $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER pg_test_accruals_claimed BEFORE UPDATE ON accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION pg_test_accruals_claimed()")
    )
    numbers_before = await last_voucher_number(session, seed.company_id)
    result = await as_actor(CRON, lambda: post_due_installments(session, seed.company_id, today="2026-02-05"))
    assert (result.posted, result.failed, result.skipped) == (0, 1, 0)
    assert await last_voucher_number(session, seed.company_id) == numbers_before

    links = await event_links(session, seed.company_id)
    [february] = [link for link in links if link["kind"] == "ledger.accrual" and link["occurred_on"] == "2026-02-01"]
    # The draft the event was linked to never got a number: cancelled, not reversed.
    assert (february["entry_status"], february["evidence"], february["actor_type"]) == ("cancelled", {"link_basis": "system_derived"}, "cron")
    assert [link for link in links if link["kind"] == "ledger.storno"] == []
    month = (await installments_of(session, schedule_id))[1]
    assert (month["period_month"], month["status"]) == ("2026-02-01", "pending")
    assert "could not be marked posted" in month["last_error"]
    await expect_no_voucher_gaps(session, seed.company_id)

  @pytest.mark.parametrize("table", ["business_events", "business_event_entries"])
  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, world: World, posting_events: Callable[[str], None], table: Literal["business_events", "business_event_entries"]
  ) -> None:
    session = world.session
    restore = await fail_inserts(session, table)

    # Shadow: every door posts, without its events (or their links).
    posting_events("shadow")
    seed = await seed_all(world)
    before = await last_voucher_number(session, seed.company_id)
    for flow in FLOWS:
      await run_flow(seed, flow)
    assert await last_voucher_number(session, seed.company_id) == before + VERIFIKAT
    assert not any((await link_counts(session, seed.company_id)).values())

    # Strict: each door refuses before a voucher number is drawn.
    posting_events("strict")
    refused = await seed_all(world)
    drawn = await last_voucher_number(session, refused.company_id)
    # A catch-up month that cannot post stays pending with its error, as any failed month does.
    await run_flow(refused, INSURANCE_FLOW)
    months = (await installments_of(session, refused.schedules["insurance"]))[:3]
    assert [month["status"] for month in months] == ["pending"] * 3
    assert "refused" in months[0]["last_error"] or "business_event" in months[0]["last_error"]
    await refuses(refused, CRON_FLOW, "PostDueResult")
    await run_flow(refused, SERVICE_FLOW)
    await refuses(refused, DISSOLVE_FLOW, "refused|business_event")
    await refuses(refused, YEAR_END_FLOW, "assert 500 == 200")
    assert await last_voucher_number(session, refused.company_id) == drawn

    # A credit's stornos: their dissolutions posted in shadow, the stornos refused under strict.
    posting_events("shadow")
    await as_actor(CRON, lambda: post_due_installments(session, refused.company_id, today="2026-03-05"))
    posting_events("strict")
    before_credit = await last_voucher_number(session, refused.company_id)
    assert before_credit > drawn
    await refuses(refused, CREDIT_FLOW, "cancelled_schedules: 0 != 1")
    assert await last_voucher_number(session, refused.company_id) == before_credit
    await expect_no_voucher_gaps(session, refused.company_id)

    # With nothing refused, strict posts every flow with its events, the next numbers in the series: none of the
    # refusals above left a gap.
    await restore()
    seed = await seed_all(world)
    for flow in FLOWS:
      await run_flow(seed, flow)
    counts = list((await link_counts(session, seed.company_id)).values())
    # The three invoices' own verifikat, posted through the engine directly, have none.
    assert sorted(counts) == [0] * 3 + [1] * VERIFIKAT
    await expect_no_voucher_gaps(session, seed.company_id)
