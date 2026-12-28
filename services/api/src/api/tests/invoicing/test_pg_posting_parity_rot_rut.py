"""Port of tests/pg/posting-parity-rot-rut.pg.test.ts: the posting port, step 2f-2. Booking output does not change when the
ROT/RUT postings move onto the port: Skatteverket's payout of a begäran, the payout of several begäran in one transfer, the
reclaim of a refused share and the migrated invoice's deduction reclassification.

Each producer is driven through its real door on a freshly seeded aktiebolag whose RUT invoices are issued through the issue
step (the receivable split over 1510 and 1513): the settle route (a begäran paid in full; a partial beslut paid to another
bank account), the bank row match route (one begäran; two paid in one transfer), the staged settle_rot_rut_payout approval,
the reclaim route, and the migrated deduction step of the Visma migration (apply_migrated_deduction). Two flows storno a
verifikat a moved door posted, so the engine's reversal hooks run on it: the reclaim hook hands the refused share back to
Skatteverket's side, the migrated deduction hook puts the deduction back on 1510. Every verifikat a door writes is dumped
normalised together with the invoices, the payout requests and the bank lines, and compared with the committed fixture
(tests/fixtures/posting-parity-rot-rut.fixture.json), taken before these producers went through the port. A flow's setup is
not part of its dump. With POSTING_EVENTS=shadow the dump is the same and every verifikat a moved door wrote has exactly one
event; the stornos made directly through the engine carry none. A failed event or link write still posts under shadow; under
strict every door stops before a voucher number is drawn, and no gap is left.

The stand-ins (the staged approvals while agent's commit is a stub, the PDF's rendering and storage, the refusing triggers)
are those of test_pg_posting_parity_invoice_payments.py. The begäran are written as rows with the beslut already on them, as
in the TS. The TS's PostgREST shim and its grammar assertion have no counterpart. Amounts are compared through trim_scale,
the fixture's too.
"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import run_with_actor
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.invoices.migrated_deduction_apply import DeductionApplied, apply_migrated_deduction
from api.invoices.migrated_deduction_plan import ApplyPlan, PlanExpected, PlannedItemDeduction
from api.invoices.migrated_deduction_rpc import MigratedDeductionTrail
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import scalar
from api.tests.invoicing import test_pg_posting_parity_invoice_payments as payments_parity
from api.tests.invoicing import test_pg_posting_parity_invoices as invoices_parity
from api.tests.invoicing.test_pg_posting_parity_invoice_payments import approve, staged_draft
from api.tests.invoicing.test_pg_posting_parity_invoices import Seed, issue
from api.tests.purchasing.test_pg_posting_parity_supplier_payments import (
  EVENT_TABLES,
  LIVE,
  USER,
  Outcome,
  bank_row,
  dump_entries,
  post,
  refusing,
  source_types,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-rot-rut.fixture.json"
STAGED = "agent_proposed_user_approved"


@dataclass(frozen=True)
class Prepared:
  """What a flow's setup made: the records its door acts on. `row`: the bank line; `work_item`: a migrated invoice's work row."""

  invoice: str
  requests: tuple[str, ...] = ()
  row: str = ""
  work_item: str = ""


type EntryRole = Literal["rot_rut_payout", "rot_rut_reclaim", "rot_rut_reclassification"]


@dataclass(frozen=True)
class ExpectedEvent:
  """The business event shadow mode records for a flow, and the source type of the verifikat it is linked to. No party:
  Skatteverket has no party row, a begäran spans customers, a reclassification moves the company's own receivable. `subject`:
  whether the flow's invoice is the subject (a begäran has no handle)."""

  occurred_on: str
  amount: int
  kind: Literal["se.rot_rut.payout_received", "se.rot_rut.reclaimed", "se.rot_rut.reclassified"] = "se.rot_rut.payout_received"
  entry: EntryRole = "rot_rut_payout"
  subject: bool = False
  link_basis: str = "user_created"
  link_evidence: dict[str, Any] | None = None
  direction: Literal["in"] | None = None


def matched(occurred_on: str, amount: int, link_basis: str = "user_confirmed") -> ExpectedEvent:
  return ExpectedEvent(occurred_on, amount, link_basis=link_basis, direction="in")


def reclaimed(occurred_on: str, amount: int) -> ExpectedEvent:
  return ExpectedEvent(occurred_on, amount, "se.rot_rut.reclaimed", "rot_rut_reclaim")


def reclassified(occurred_on: str) -> ExpectedEvent:
  return ExpectedEvent(occurred_on, 3750, "se.rot_rut.reclassified", "rot_rut_reclassification", True, "import_carried_over", {"source_system": "visma"})


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door. `reversed`: the flow then stornos the door's verifikat directly through the
  engine, which writes no event."""

  name: str
  setup: Callable[[Seed], Awaitable[Prepared]]
  run: Callable[[Seed, Prepared], Awaitable[Outcome]]
  event: ExpectedEvent
  reversed: bool = False


# ── the records ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def rut_invoice(seed: Seed, day: str, hours: int, rate: float = 400) -> str:
  """A RUT invoice to the private customer through the staged create_invoice door, issued by Markera som skickad: `hours` of
  cleaning at `rate` kr and 800 kr of material, 25 % moms, half the work incl. moms from Skatteverket."""
  work = {"description": "Städning", "quantity": hours, "unit": "tim", "unit_price": rate, "vat_rate": 25}
  deduction = {"deduction_type": "rut", "labor_hours": hours, "work_type": "STAD"}
  material = {"description": "Material", "quantity": 1, "unit": "st", "unit_price": 800, "vat_rate": 25}
  invoice_id = await staged_draft(seed, seed.private, day, "SEK", {**work, **deduction}, material)
  await issue(seed, invoice_id)
  return invoice_id


async def payout_request(seed: Seed, invoice_id: str, status: str = "submitted", decided: Callable[[int], int] | None = None) -> str:
  """A begäran over the invoice for the whole kronor of its deduction (BegartBelopp), with Skatteverket's beslut recorded:
  `decided` of the requested amount, its status following the beslut (submitted while undecided)."""
  requested = int(await scalar(seed.session, "SELECT floor(deduction_total) FROM invoices WHERE id = CAST(:i AS uuid)", i=invoice_id))
  granted = decided(requested) if decided else None
  number = 1 + await scalar(seed.session, "SELECT count(*) FROM rot_rut_payout_requests WHERE company_id = :c", c=seed.company_id)
  request_id = await scalar(
    seed.session,
    """
    INSERT INTO rot_rut_payout_requests
      (company_id, user_id, deduction_type, name, status, requested_total, decided_total, decided_at, submitted_at, file_name)
    VALUES (:c, :u, 'rut', :name, :status, :requested, CAST(:decided AS numeric),
            CASE WHEN CAST(:decided AS numeric) IS NOT NULL THEN CAST('2026-01-20T09:00:00Z' AS timestamptz) END, '2026-01-15T09:00:00Z', :file)
    RETURNING id::text
    """,
    c=seed.company_id,
    u=seed.user_id,
    name=f"RUT 2026-{number:02d}",
    status=status,
    requested=requested,
    decided=granted,
    file=f"rut-{number}.xml",
  )
  await seed.session.execute(
    text("""
      INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount)
      VALUES (CAST(:r AS uuid), CAST(:i AS uuid), :requested, :decided)
    """),
    {"r": request_id, "i": invoice_id, "requested": requested, "decided": granted},
  )
  return request_id


async def payout_row(seed: Seed, day: str, description: str, *request_ids: str) -> str:
  """The bank line of what Skatteverket pays for these begäran: decided, or else requested."""
  amount = await scalar(
    seed.session,
    "SELECT sum(coalesce(decided_total, requested_total)) FROM rot_rut_payout_requests WHERE id = ANY(CAST(:ids AS uuid[]))",
    ids=list(request_ids),
  )
  return await bank_row(seed, day, description, amount)


async def migrated_invoice(seed: Seed, number: str) -> Prepared:
  """An invoice the Visma migration brought over: 8 000 net and 2 000 moms, the work row 6 000 and 1 500 moms, so a 50 % RUT
  deduction is 3 750; the whole invoice sits on 1510 and nothing is paid."""
  invoice_id, work_item = uuid4(), uuid4()
  await insert_row(
    seed.session,
    "invoices",
    {
      "id": invoice_id,
      "user_id": seed.user_id,
      "company_id": seed.company_id,
      "customer_id": seed.private,
      "invoice_number": number,
      "invoice_date": date(2026, 8, 3),
      "due_date": date(2026, 9, 2),
      "currency": "SEK",
      "subtotal": 8000,
      "vat_amount": 2000,
      "total": 10000,
      "vat_treatment": "standard_25",
      "vat_rate": 25,
      "status": "sent",
      "paid_amount": 0,
      "remaining_amount": 10000,
    },
  )
  common = {"invoice_id": invoice_id, "vat_rate": 25, "line_type": "product"}
  work = {"description": "Städning", "quantity": 12, "unit": "tim", "unit_price": 500, "line_total": 6000, "vat_amount": 1500}
  material = {"description": "Material", "quantity": 1, "unit": "st", "unit_price": 2000, "line_total": 2000, "vat_amount": 500}
  await insert_row(seed.session, "invoice_items", {"id": work_item, "sort_order": 1, **common, **work})
  await insert_row(seed.session, "invoice_items", {"id": uuid4(), "sort_order": 2, **common, **material})
  return Prepared(str(invoice_id), work_item=str(work_item))


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def settle(seed: Seed, request_id: str, payment_date: str, **body: Any) -> Outcome:
  return await post(seed, f"/rot-rut/payout-requests/{request_id}/settle", {"payment_date": payment_date, **body})


async def reclaim(seed: Seed, request_id: str, booking_date: str) -> Outcome:
  return await post(seed, f"/rot-rut/payout-requests/{request_id}/reclaim", {"booking_date": booking_date})


async def match_one(seed: Seed, p: Prepared) -> Outcome:
  return await post(seed, f"/transactions/{p.row}/match-rot-rut-payout", {"request_id": p.requests[0]})


async def match_set(seed: Seed, p: Prepared) -> Outcome:
  return await post(seed, f"/transactions/{p.row}/match-rot-rut-payout", {"request_ids": list(p.requests)})


async def match_staged(seed: Seed, p: Prepared) -> Outcome:
  return await approve(seed, "settle_rot_rut_payout", {"transaction_id": p.row, "request_ids": list(p.requests)})


async def apply_deduction(seed: Seed, p: Prepared, number: str, booking_date: str) -> Outcome:
  """The deduction step of the migration run, as the deduction backfill calls it."""
  plan = ApplyPlan(
    invoice_id=p.invoice,
    deduction_type="rut",
    deduction_total=Decimal(3750),
    personnummer="198001011231",
    paid_on=None,
    resulting_status="sent",
    expected=PlanExpected(status="sent", total=Decimal(10000), paid_amount=Decimal(0), payment_count=0, item_count=2),
    items=(
      PlannedItemDeduction(
        id=p.work_item,
        line_total=Decimal(6000),
        vat_amount=Decimal(1500),
        deduction_amount=Decimal(3750),
        labor_hours=Decimal(12),
        work_type="STAD",
      ),
    ),
  )
  trail = MigratedDeductionTrail(provider="visma", consent_id=None, correlation_id=str(uuid4()))
  outcome = await apply_migrated_deduction(seed.session, seed.company_id, seed.user_id, plan, booking_date=booking_date, invoice_number=number, trail=trail)
  return Outcome(200 if isinstance(outcome, DeductionApplied) and outcome.applied else 409, outcome)


async def reverse_live_entry(seed: Seed, source_type: EntryRole, source_id: str) -> None:
  """Storno the one live verifikat of the source directly through the engine."""
  [entry] = await rows(
    seed.session,
    "SELECT id::text AS id FROM journal_entries WHERE source_id = CAST(:i AS uuid) AND source_type = :t AND status = 'posted'",
    i=source_id,
    t=source_type,
  )
  await reverse_entry(seed.session, seed.company_id, seed.user_id, entry["id"])


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────────


def begaran(
  day: str, hours: int, rate: float = 400, status: str = "submitted", decided: Callable[[int], int] | None = None, row: tuple[str, str] | None = None
) -> Callable[[Seed], Awaitable[Prepared]]:
  """An issued RUT invoice and its begäran; with `row` (day, text) the bank line paying it."""

  async def setup(seed: Seed) -> Prepared:
    invoice_id = await rut_invoice(seed, day, hours, rate)
    request_id = await payout_request(seed, invoice_id, status, decided)
    return Prepared(invoice_id, (request_id,), await payout_row(seed, *row, request_id) if row else "")

  return setup


async def _two_begaran_in_one_transfer(seed: Seed) -> Prepared:
  first = await rut_invoice(seed, "2026-03-03", 14)
  second = await rut_invoice(seed, "2026-03-04", 16)
  requests = (await payout_request(seed, first), await payout_request(seed, second))
  return Prepared(first, requests, await payout_row(seed, "2026-03-23", "SKATTEVERKET RUT x2", *requests))


async def _reclaimed_then_reversed(seed: Seed, p: Prepared) -> Outcome:
  outcome = await reclaim(seed, p.requests[0], "2026-06-22")
  await reverse_live_entry(seed, "rot_rut_reclaim", p.requests[0])
  return outcome


async def _reclassified_then_reversed(seed: Seed, p: Prepared) -> Outcome:
  outcome = await apply_deduction(seed, p, "V-9002", "2026-08-21")
  await reverse_live_entry(seed, "rot_rut_reclassification", p.invoice)
  return outcome


RECLAIM_REVERSED = Flow(
  "reversal hook: a reclaim, reversed, hands the refused share back to Skatteverket's side",
  begaran("2026-06-01", 24, status="rejected", decided=lambda _: 0),
  _reclaimed_then_reversed,
  reclaimed("2026-06-22", 6000),
  reversed=True,
)
RECLASSIFICATION_REVERSED = Flow(
  "reversal hook: a reclassification, reversed, puts the deduction back on 1510",
  lambda seed: migrated_invoice(seed, "V-9002"),
  _reclassified_then_reversed,
  reclassified("2026-08-21"),
  reversed=True,
)
FLOWS = [
  Flow(
    "settle (dashboard): a begäran paid in full to the default account",
    begaran("2026-02-02", 7, 401.3),
    lambda seed, p: settle(seed, p.requests[0], "2026-02-20"),
    ExpectedEvent("2026-02-20", 1755),
  ),
  Flow(
    "settle (dashboard): a partial beslut, the paid share cleared and the rest left on 1513",
    begaran("2026-02-03", 10, status="partially_paid", decided=lambda _: 2000),
    lambda seed, p: settle(seed, p.requests[0], "2026-02-21", bank_account="1940"),
    ExpectedEvent("2026-02-21", 2000),
  ),
  Flow(
    "bank match (dashboard): a bank row matched to its begäran",
    begaran("2026-03-02", 12, row=("2026-03-20", "SKATTEVERKET RUT")),
    match_one,
    matched("2026-03-20", 3000),
  ),
  Flow(
    "bank match (dashboard): one transfer paying two begäran, one voucher with a 1513 leg each",
    _two_begaran_in_one_transfer,
    match_set,
    matched("2026-03-23", 7500),
  ),
  Flow(
    "bank match (staged): a settle_rot_rut_payout approved",
    begaran("2026-04-01", 18, row=("2026-04-20", "SKATTEVERKET RUT agent")),
    match_staged,
    matched("2026-04-20", 4500, STAGED),
  ),
  Flow(
    "reclaim (dashboard): a refused RUT share booked back onto the customer",
    begaran("2026-05-04", 20, status="rejected", decided=lambda _: 0),
    lambda seed, p: reclaim(seed, p.requests[0], "2026-05-25"),
    reclaimed("2026-05-25", 5000),
  ),
  Flow(
    "reclaim (dashboard): the refused part of a partial beslut booked back onto the customer",
    begaran("2026-05-05", 22, status="partially_paid", decided=lambda requested: requested - 1500),
    lambda seed, p: reclaim(seed, p.requests[0], "2026-05-26"),
    reclaimed("2026-05-26", 1500),
  ),
  RECLAIM_REVERSED,
  Flow(
    "migrated deduction: a Visma invoice's RUT deduction moved from 1510 to 1513",
    lambda seed: migrated_invoice(seed, "V-9001"),
    lambda seed, p: apply_deduction(seed, p, "V-9001", "2026-08-20"),
    reclassified("2026-08-20"),
  ),
  RECLASSIFICATION_REVERSED,
]


# ── the dump ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_voucher = payments_parity._voucher

# What the doors and the hooks write beside the verifikat. The invoices are listed by number, the order they were made in,
# which the TS read off created_at: here every row of a test has one now().
REGISTER = {
  "invoices": f"""
    SELECT i.invoice_number, i.status, trim_scale(i.total)::text AS total, trim_scale(i.paid_amount)::text AS paid_amount,
           trim_scale(i.remaining_amount)::text AS remaining_amount, trim_scale(i.deduction_total)::text AS deduction_total,
           trim_scale(i.deduction_reclaimed_total)::text AS deduction_reclaimed_total, {_voucher("je")} AS voucher,
           (SELECT jsonb_agg(jsonb_build_object('description', it.description, 'deduction_type', it.deduction_type,
                                                'deduction_amount', trim_scale(it.deduction_amount)::text) ORDER BY it.sort_order)
              FROM invoice_items it WHERE it.invoice_id = i.id) AS items
      FROM invoices i
      LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
     WHERE i.company_id = :c
     ORDER BY i.invoice_number COLLATE "C"
  """,
  "payoutRequests": f"""
    SELECT r.name, r.status, trim_scale(r.requested_total)::text AS requested_total, trim_scale(r.decided_total)::text AS decided_total,
           {_voucher("sje")} AS settlement_voucher, {_voucher("rje")} AS reclaim_voucher,
           (SELECT jsonb_agg(jsonb_build_object('invoice_number', i.invoice_number, 'requested', trim_scale(it.requested_amount)::text,
                                                'decided', trim_scale(it.decided_amount)::text, 'reclaimed', trim_scale(it.reclaimed_amount)::text)
                             ORDER BY i.invoice_number)
              FROM rot_rut_payout_request_items it JOIN invoices i ON i.id = it.invoice_id
             WHERE it.request_id = r.id) AS items
      FROM rot_rut_payout_requests r
      LEFT JOIN journal_entries sje ON sje.id = r.settlement_journal_entry_id
      LEFT JOIN journal_entries rje ON rje.id = r.reclaim_journal_entry_id
     WHERE r.company_id = :c
     ORDER BY r.name
  """,
  "transactions": f"""
    SELECT t.date::text AS date, t.description, trim_scale(t.amount)::text AS amount, t.category, t.is_business, t.link_basis,
           {_voucher("je")} AS voucher
      FROM transactions t
      LEFT JOIN journal_entries je ON je.id = t.journal_entry_id
     WHERE t.company_id = :c
     ORDER BY t.date, t.description
  """,
}


def fixture() -> dict[str, Any]:
  return invoices_parity.fixture(FIXTURE)


@dataclass(frozen=True)
class FlowRun:
  # {dumps, register}, as the fixture holds them.
  recorded: dict[str, Any]
  # Per flow: its records, and the verifikat its door wrote as (id, source type).
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]]


async def run_flows(seed: Seed) -> FlowRun:
  dumps: list[dict[str, Any]] = []
  posted: list[tuple[Flow, Prepared, list[tuple[str, str]]]] = []
  for flow in FLOWS:
    prepared = await run_with_actor(USER, lambda flow=flow: flow.setup(seed))
    before = await source_types(seed)
    outcome = await run_with_actor(USER, lambda flow=flow, prepared=prepared: flow.run(seed, prepared))
    assert outcome.status == 200, f"{flow.name}: {outcome}"
    written = [(entry_id, source) for entry_id, source in (await source_types(seed)).items() if entry_id not in before]
    assert written, f"{flow.name}: the door wrote a verifikat"
    posted.append((flow, prepared, written))
    dumps.append({"flow": flow.name, "entries": await dump_entries(seed.session, seed.company_id, [entry_id for entry_id, _ in written])})
  register = {table: await rows(seed.session, sql, c=seed.company_id) for table, sql in REGISTER.items()}
  return FlowRun({"dumps": dumps, "register": register}, posted)


# ── the doors under a refusing database ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DoorSet:
  """One door each, on records prepared beforehand (the RUT invoices issued, the begäran recorded, the bank rows in the
  feed): the settle route, the bank row match (one begäran; two in one transfer), the staged settle_rot_rut_payout, the
  reclaim route and the migrated deduction step. Each posts one verifikat."""

  doors: list[Callable[[], Awaitable[Outcome]]]
  requests: list[str]
  migrated: str

  async def run(self) -> list[Outcome]:
    return [await door() for door in self.doors]


async def prepare_doors(seed: Seed, n: int, day: str) -> DoorSet:
  async def request(k: int, status: str = "submitted", decided: Callable[[int], int] | None = None) -> tuple[str, str]:
    invoice_id = await rut_invoice(seed, day, 30 + n * 8 + k * 2)
    return invoice_id, await payout_request(seed, invoice_id, status, decided)

  async def with_row(tag: str, *made: tuple[str, str]) -> Prepared:
    requests = tuple(request_id for _, request_id in made)
    return Prepared(made[0][0], requests, await payout_row(seed, day, f"SKATTEVERKET {n} {tag}", *requests))

  _, to_settle = await request(0)
  one = await with_row("a", await request(1))
  two = await with_row("b", await request(2), await request(3))
  staged = await with_row("c", await request(4))
  _, to_reclaim = await request(5, "rejected", lambda _: 0)
  number = f"V-{9100 + n}"
  migrated = await migrated_invoice(seed, number)
  return DoorSet(
    [
      lambda: settle(seed, to_settle, day),
      lambda: match_one(seed, one),
      lambda: match_set(seed, two),
      lambda: match_staged(seed, staged),
      lambda: reclaim(seed, to_reclaim, day),
      lambda: apply_deduction(seed, migrated, number, day),
    ],
    [to_settle, *one.requests, *two.requests, *staged.requests, to_reclaim],
    migrated.invoice,
  )


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  return await payments_parity.prepare_session(session, monkeypatch)


@pytest.fixture
def seeded(db: AsyncSession, client: httpx.AsyncClient, user: User) -> Callable[[], Awaitable[Seed]]:
  """A freshly seeded company, the test user's active one."""
  return lambda: invoices_parity.seed_all(db, client, user)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParityRotRut:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    assert (await run_flows(await seeded())).recorded == fixture()

  async def test_off_writes_no_business_event(self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    seed = await seeded()
    await run_flows(seed)
    assert await event_links(db, seed.company_id) == []

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_verifikat_a_moved_door_wrote(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(await seeded())
    posting_events("shadow")
    seed = await seeded()
    shadow = await run_flows(seed)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    # Every verifikat a moved door wrote has exactly one link; a storno made directly through the engine has none.
    counts = await link_counts(db, seed.company_id)
    written = {entry_id: source for _, _, entries in shadow.posted for entry_id, source in entries}
    assert {entry_id: counts[entry_id] for entry_id in written} == {entry_id: 0 if source == "storno" else 1 for entry_id, source in written.items()}

    links = await event_links(db, seed.company_id)
    assert len({link["id"] for link in links if link["journal_entry_id"] in written}) == len(FLOWS)
    keys = {
      found["id"]: found["idempotency_key"]
      for found in await rows(db, "SELECT id::text AS id, idempotency_key FROM business_events WHERE company_id = :c", c=seed.company_id)
    }
    for flow, prepared, entries in shadow.posted:
      expected = flow.event
      assert sorted(source for _, source in entries) == sorted([expected.entry, *(["storno"] if flow.reversed else [])]), flow.name
      [wanted] = [entry_id for entry_id, source in entries if source == expected.entry]
      [owner] = {link["id"] for link in links if link["journal_entry_id"] == wanted}
      own = [link for link in links if link["id"] == owner]
      assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == {wanted}, flow.name
      event = own[0]
      columns = {
        "kind": expected.kind,
        "role": "produced",
        "category": None,
        "occurred_on": expected.occurred_on,
        "subject_type": "invoice" if expected.subject else None,
        "subject_id": prepared.invoice if expected.subject else None,
        "party_type": None,
        "party_id": None,
        "currency": "SEK",
        "amount": expected.amount,
        "amount_sek": expected.amount,
        "tax_amounts": [],
        "jurisdiction": "SE",
        "actor_type": "user",
      }
      assert {key: event[key] for key in columns} == columns, flow.name
      assert keys[owner] is None, flow.name
      evidence = event["evidence"]
      assert evidence.get("link_basis") == expected.link_basis, flow.name
      assert evidence.get("direction") == expected.direction, flow.name
      assert (event["mapping_version"] or "").startswith("se.rot-rut-lines@"), f"{flow.name}: {event['mapping_version']}"
      operation_id = event["pending_operation_id"]
      if expected.link_basis == STAGED:
        assert operation_id is not None, flow.name
        assert evidence.get("link_evidence") == {"pending_operation_id": operation_id}, flow.name
      else:
        assert operation_id is None, flow.name
        assert evidence.get("link_evidence") == expected.link_evidence, flow.name
      # References only: no customer name or personnummer in the evidence.
      assert not re.search("Privatkund|19800101", json.dumps(evidence, ensure_ascii=False)), flow.name

    # The hooks ran on the stornos exactly as with the port off (the registers above are equal); here, that they did run at
    # all.
    [reclaim_request] = [p.requests[0] for flow, p, _ in shadow.posted if flow is RECLAIM_REVERSED]
    handed_back = await rows(
      db,
      """
      SELECT r.reclaim_journal_entry_id, it.reclaimed_amount, i.deduction_reclaimed_total
        FROM rot_rut_payout_requests r
        JOIN rot_rut_payout_request_items it ON it.request_id = r.id
        JOIN invoices i ON i.id = it.invoice_id
       WHERE r.id = CAST(:r AS uuid)
      """,
      r=reclaim_request,
    )
    assert handed_back == [{"reclaim_journal_entry_id": None, "reclaimed_amount": None, "deduction_reclaimed_total": 0}]
    [migrated] = [p.invoice for flow, p, _ in shadow.posted if flow is RECLASSIFICATION_REVERSED]
    reverted = await rows(db, "SELECT deduction_total, remaining_amount FROM invoices WHERE id = CAST(:i AS uuid)", i=migrated)
    assert reverted == [{"deduction_total": 0, "remaining_amount": 10000}]

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_every_door_before_a_voucher_number_is_drawn(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(seed, posting_events))

  async def _failed_event_and_link_writes(self, seed: Seed, posting_events: Callable[[str], None]) -> None:
    db = seed.session

    async def drawn_numbers() -> int:
      return await last_voucher_number(db, seed.company_id)

    async def links_written_since(before: dict[str, str]) -> list[int]:
      return [links for entry_id, links in (await link_counts(db, seed.company_id)).items() if entry_id not in before]

    for i, table in enumerate(EVENT_TABLES):
      # Shadow: every door posts, without the event (or its link).
      posting_events("shadow")
      doors = await prepare_doors(seed, 2 * i + 1, ("2026-09-01", "2026-09-08")[i])
      before, drawn = await source_types(seed), await drawn_numbers()
      async with refusing(db, table):
        outcomes = await doors.run()
      assert [outcome.status for outcome in outcomes] == [200] * 6, (table, outcomes)
      assert await links_written_since(before) == [0] * 6, table
      assert await drawn_numbers() == drawn + 6, table

      # Strict: each door stops before a voucher number is drawn.
      doors = await prepare_doors(seed, 2 * i + 2, ("2026-09-15", "2026-09-22")[i])
      before, drawn = await source_types(seed), await drawn_numbers()
      posting_events("strict")
      async with refusing(db, table):
        outcomes = await doors.run()
      assert all(outcome.status >= 400 for outcome in outcomes), (table, outcomes)
      assert await drawn_numbers() == drawn, table
      # Nothing reached the books: no posted verifikat, every begäran unsettled and unreclaimed, the migrated invoice
      # without a deduction.
      live = await rows(db, "SELECT id::text AS id FROM journal_entries WHERE company_id = :c AND status <> 'cancelled'", c=seed.company_id)
      assert {entry["id"] for entry in live} <= set(before), table
      requests = await rows(
        db,
        "SELECT settlement_journal_entry_id, reclaim_journal_entry_id FROM rot_rut_payout_requests WHERE id = ANY(CAST(:ids AS uuid[]))",
        ids=doors.requests,
      )
      assert requests == [{"settlement_journal_entry_id": None, "reclaim_journal_entry_id": None}] * 6, table
      assert await scalar(db, "SELECT deduction_total FROM invoices WHERE id = CAST(:i AS uuid)", i=doors.migrated) == 0, table

    # With nothing refused, strict books every door with its event, the next numbers in each series: none of the refusals
    # above left a gap.
    posting_events("shadow")
    doors = await prepare_doors(seed, 5, "2026-09-29")
    before, drawn = await source_types(seed), await drawn_numbers()
    posting_events("strict")
    outcomes = await doors.run()
    assert [outcome.status for outcome in outcomes] == [200] * 6, outcomes
    assert await drawn_numbers() == drawn + 6
    assert await links_written_since(before) == [1] * 6
    series = await rows(db, "SELECT DISTINCT voucher_series FROM journal_entries WHERE company_id = :c AND voucher_number IS NOT NULL", c=seed.company_id)
    assert series
    for found in series:
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, found["voucher_series"]) == [], found
