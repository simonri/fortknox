"""Ports of src/lib/collections/__tests__/{autopilot,autopilot-decision-backlog}.test.ts, and the cases of
src/app/api/collections/ladder/cron/__tests__/route.test.ts the library decides: the job over the real library and database.

The backlog's 100 ids per request was PostgREST's URL limit; here one query takes them all, so only what is listed is asserted."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.observability.trace_context import run_with_trace
from api.invoices import collections_autopilot as autopilot
from api.invoices import jobs
from api.invoices.collections_autopilot import (
  LADDER_RUN_BUDGET_MS,
  bank_exclusion,
  batch_title,
  decision_exclusion,
  ladder_due_cutoff,
  resolve_batch_owner,
  run_ladder_cron,
  scan_decision,
)
from api.invoices.collections_flags import CollectionsGateFacts
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member
from api.tests.invoicing.collections_world import (
  CUSTOMER_NAME,
  ENV_ON,
  INVOICE_NUMBER,
  LADDER_ENV,
  OPENED_AT,
  CaseWorld,
  create_case_world,
  insert_connection,
  install_batch_fakes,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

BATCH = "collections_daily_batch"


@pytest.fixture(autouse=True)
def _batch_owner(monkeypatch: pytest.MonkeyPatch) -> None:
  install_batch_fakes(monkeypatch)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


class TestPureRules:
  def test_considers_invoices_due_on_or_before_today_minus_the_ladder_days(self) -> None:
    assert ladder_due_cutoff("2026-10-06", 10) == "2026-09-26"

  def test_names_the_bank_outcome_that_keeps_an_invoice_out(self) -> None:
    assert [bank_exclusion(o) for o in ("pass", "candidates", "stale", "no_bank")] == [None, "candidates", "bank_stale", "bank_stale"]

  def test_ignores_an_invoice_already_at_the_provider_past_delivery_and_starts_a_watching_one(self) -> None:
    eligibility = {"blocks": [{"code": "elig_open_case"}], "deliveryAttestation": None, "responseAttestation": None}

    def decide(stage: str) -> dict[str, Any]:
      case = {"id": "c", "stage": stage, "submission_status": "registered"}
      return scan_decision(eligibility=eligibility, open_case=case, imported=False, customer_excluded=False)

    assert decide("reminder") == {"kind": "ignore"}
    assert decide("invoice_sent") == {"kind": "check_bank", "itemKind": "start"}

  def test_titles_the_staged_operation_in_swedish(self) -> None:
    assert batch_title("2026-10-06", 1) == "Inkassoomgång 2026-10-06: 1 faktura att granska"
    assert batch_title("2026-10-06", 3) == "Inkassoomgång 2026-10-06: 3 fakturor att granska"

  @pytest.mark.parametrize(
    ("remaining", "outstanding", "outcome", "excluded"),
    [
      (1250, 1250, "pass", None),
      (0, 1250, "pass", ("ineligible", "elig_paid")),
      (1000, 1250, "pass", ("ineligible", "payment_not_reported")),
      (1250, None, "candidates", ("candidates", None)),
      (1250, 1250, "stale", ("bank_stale", None)),
      (1250, 1250, "no_bank", ("bank_stale", None)),
    ],
  )
  def test_names_why_a_waiting_decision_stays_out(self, remaining: int, outstanding: int | None, outcome: str, excluded: Any) -> None:
    check = {"outcome": outcome, "freshness": "stale", "candidates": []}
    provider = None if outstanding is None else Decimal(outstanding)
    assert decision_exclusion(ledger_remaining=Decimal(remaining), provider_outstanding=provider, bank_check=check) == excluded


async def below_the_minimum(w: CaseWorld) -> None:
  await w.set("collection_connections", (await w.connection())["id"], minimum_amount=5000)


async def imported(w: CaseWorld) -> None:
  await w.run(
    """INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
       VALUES (:c, :u, 'fortnox', '1', 'salesInvoices', '1', CAST(:i AS uuid))""",
    c=w.company,
    u=w.user,
    i=w.invoice,
  )


async def not_delivered(w: CaseWorld) -> None:
  await w.run("UPDATE invoice_deliveries SET provider_status = 'bounced', provider_status_at = now() WHERE invoice_id = CAST(:i AS uuid)", i=w.invoice)


async def answered(w: CaseWorld) -> None:
  await w.run(
    """INSERT INTO invoice_reminders (company_id, user_id, invoice_id, reminder_level, email_to, response_type)
       VALUES (:c, :u, CAST(:i AS uuid), 1, 'kund@example.test', 'disputed')""",
    c=w.company,
    u=w.user,
    i=w.invoice,
  )


async def stale_bank(w: CaseWorld) -> None:
  await w.set("bank_connections", w.bank, last_synced_at=OPENED_AT - timedelta(hours=30))


async def possible_payment(w: CaseWorld) -> None:
  await w.bank_row(day="2026-09-20", description=f"Betalning {INVOICE_NUMBER}")


async def excluded_customer(w: CaseWorld) -> None:
  await w.set("customers", w.customer, collections_excluded=True)


@pytest.mark.asyncio
class TestGatherDailyBatch:
  async def test_proposes_an_overdue_delivered_unpaid_invoice_whose_bank_check_passed(self, world: CaseWorld) -> None:
    assert await world.gather() == {
      "batchDate": "2026-10-06",
      "dueOnOrBefore": "2026-09-26",
      "excluded": [],
      "items": [
        {
          "kind": "open",
          "invoice_id": world.invoice,
          "case_id": None,
          "invoice_number": INVOICE_NUMBER,
          "customer_name": CUSTOMER_NAME,
          "due_date": "2026-08-31",
          "remaining_amount": 1250,
          "start_step": "reminder",
          "decision_kind": None,
          "reminder_fee_agreed": True,
          "bank_check": "pass",
        }
      ],
    }

  async def test_proposes_the_inkassokrav_instead_of_a_reminder_when_no_reminder_fee_is_agreed(self, world: CaseWorld) -> None:
    await world.set("collection_connections", (await world.connection())["id"], reminder_fee_terms_since=None)
    [item] = (await world.gather())["items"]
    assert (item["kind"], item["start_step"], item["reminder_fee_agreed"]) == ("open", "collection", False)

  async def test_leaves_out_an_invoice_not_yet_past_the_ladder_days_without_listing_it(self, world: CaseWorld) -> None:
    await world.set("invoices", world.invoice, due_date=date(2026, 9, 30))
    batch = await world.gather()
    assert (batch["items"], batch["excluded"]) == ([], [])

  @pytest.mark.parametrize(
    ("arrange", "reason"),
    [
      (below_the_minimum, "below_minimum"),
      (imported, "imported"),
      (not_delivered, "not_delivered"),
      (answered, "response"),
      (stale_bank, "bank_stale"),
      (possible_payment, "candidates"),
      (excluded_customer, "customer_excluded"),
    ],
  )
  async def test_lists_an_invoice_as_excluded_with_its_reason(self, world: CaseWorld, arrange: Callable[[CaseWorld], Any], reason: str) -> None:
    await arrange(world)
    batch = await world.gather()
    assert batch["items"] == []
    assert [(e["kind"], e["invoice_id"], e["reason"], e["block"]) for e in batch["excluded"]] == [("open", world.invoice, reason, None)]

  async def test_names_the_first_failed_requirement_of_an_otherwise_ineligible_invoice(self, world: CaseWorld) -> None:
    await world.set("invoices", world.invoice, currency="EUR")
    assert [(e["reason"], e["block"]) for e in (await world.gather())["excluded"]] == [("ineligible", "elig_currency")]

  async def test_proposes_approving_the_next_step_of_a_case_waiting_for_it(self, world: CaseWorld) -> None:
    row = await world.case_after(6)
    assert (row["stage"], row["decision_kind"]) == ("awaiting_decision", "approve_collection_notice")
    assert (await world.gather())["items"] == [
      {
        "kind": "approve_step",
        "invoice_id": world.invoice,
        "invoice_number": INVOICE_NUMBER,
        "customer_name": CUSTOMER_NAME,
        "due_date": "2026-08-31",
        "case_id": row["id"],
        "decision_kind": "approve_collection_notice",
        "start_step": None,
        "remaining_amount": 1250,
        "reminder_fee_agreed": None,
        "bank_check": "pass",
      }
    ]

  async def test_keeps_a_waiting_decision_out_while_a_bank_row_may_be_the_payment(self, world: CaseWorld) -> None:
    await world.case_after(6)
    await possible_payment(world)
    batch = await world.gather()
    assert batch["items"] == []
    assert [(e["kind"], e["reason"]) for e in batch["excluded"]] == [("approve_step", "candidates")]

  async def test_proposes_starting_reminders_on_an_invoice_the_provider_only_delivered(self, world: CaseWorld) -> None:
    row = await world.case_after(0)
    await world.set("collection_cases", row["id"], stage="invoice_sent", actions=["start", "withdraw"])
    [item] = (await world.gather())["items"]
    assert (item["kind"], item["case_id"], item["start_step"]) == ("start", row["id"], "reminder")

  async def test_says_nothing_about_an_invoice_already_at_the_provider(self, world: CaseWorld) -> None:
    await world.case_after(2)
    batch = await world.gather()
    assert (batch["items"], batch["excluded"]) == ([], [])

  async def test_lists_every_case_of_a_backlog_awaiting_a_decision_with_its_invoice(self, world: CaseWorld) -> None:
    """autopilot-decision-backlog.test.ts."""
    count = 250
    await world.run("DELETE FROM invoice_deliveries WHERE invoice_id = CAST(:i AS uuid)", i=world.invoice)
    await world.run("UPDATE invoices SET status = 'cancelled' WHERE id = CAST(:i AS uuid)", i=world.invoice)
    await world.run(
      """INSERT INTO customers (user_id, company_id, name, customer_type, collections_excluded)
         SELECT :u, :c, 'Kund ' || n, 'swedish_business', true FROM generate_series(1, CAST(:n AS int)) n""",
      u=world.user,
      c=world.company,
      n=count,
    )
    await world.run(
      """INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total,
                               remaining_amount, vat_rate, vat_treatment)
         SELECT :u, :c, id, (40000 + CAST(substr(name, 6) AS int))::text, '2026-08-01', '2026-10-01', 'overdue', 'SEK', 1000, 250, 1250, 1250, 25,
                'standard_25'
         FROM customers WHERE company_id = :c AND name LIKE 'Kund %'""",
      u=world.user,
      c=world.company,
    )
    await world.run(
      """INSERT INTO collection_cases (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref, stage,
                                       decision_kind, actions, claim_amount, bank_check)
         SELECT :c, id, CAST(:n AS uuid), 'handover', 'reminder', 'registered', 'ref-' || invoice_number, 'awaiting_decision',
                CASE WHEN invoice_number::int % 2 = 0 THEN 'approve_collection_notice' ELSE 'approve_reminder' END, ARRAY['approve_step'], 1250, '{}'
         FROM invoices WHERE company_id = :c AND invoice_number LIKE '40%'""",
      c=world.company,
      n=(await world.connection())["id"],
    )
    batch = await world.gather()
    assert batch["items"] == []
    listed = sorted(batch["excluded"], key=lambda e: e["invoice_number"])
    assert len({e["invoice_id"] for e in listed}) == count
    assert [{k: v for k, v in e.items() if k != "invoice_id"} for e in listed] == [
      {
        "kind": "approve_step",
        "invoice_number": str(40000 + n),
        "customer_name": f"Kund {n}",
        "due_date": "2026-10-01",
        "reason": "customer_excluded",
        "block": None,
      }
      for n in range(1, count + 1)
    ]


@pytest.mark.asyncio
class TestStageDailyBatch:
  async def test_stages_one_high_risk_operation_under_the_person_who_chose_the_ladder_and_contacts_no_provider(self, world: CaseWorld) -> None:
    outcome = await world.stage()
    [op] = await world.batches()
    assert outcome == {"status": "staged", "operationId": op["id"], "items": 1, "excluded": 0, "expired": 0}
    assert [op[k] for k in ("user_id", "status", "risk_level", "actor_type", "actor_label", "title", "agent_metadata")] == [
      str(world.user),
      "pending",
      "high",
      "cron",
      "Daglig inkassoomgång",
      "Inkassoomgång 2026-10-06: 1 faktura att granska",
      {"source": "collections_ladder"},
    ]
    assert (op["params"]["batch_date"], op["params"]["connection_id"]) == ("2026-10-06", (await world.connection())["id"])
    assert [i["invoice_id"] for i in op["params"]["items"]] == [world.invoice]
    assert op["preview_data"] == {
      "batch_date": "2026-10-06",
      "due_on_or_before": "2026-09-26",
      "item_count": 1,
      "excluded_count": 0,
      "counts": {"open": 1, "start": 0, "approve_step": 0},
      "remaining_total": 1250,
      "provider": "Acme Inkasso",
    }
    assert world.adapter.calls == []
    # Outside a request scope: no trace.
    assert op["trace_id"] is None

  async def test_stamps_the_trace_id_of_the_run_that_staged_the_batch(self, world: CaseWorld) -> None:
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    assert (await run_with_trace(trace_id, world.stage))["status"] == "staged"
    assert [b["trace_id"] for b in await world.batches()] == [trace_id]

  async def test_stages_nothing_when_nothing_qualifies(self, world: CaseWorld) -> None:
    await world.set("invoices", world.invoice, due_date=date(2026, 10, 1))
    assert await world.stage() == {"status": "empty", "excluded": 0, "expired": 0}
    assert await world.batches() == []

  async def test_stages_one_batch_a_day_none_while_one_is_pending_and_replaces_its_own_after_72_hours(self, world: CaseWorld) -> None:
    async def at(hours: int) -> dict[str, Any]:
      world.now = OPENED_AT + timedelta(hours=hours)
      await world.set("bank_connections", world.bank, last_synced_at=world.now - timedelta(hours=1))
      return await world.stage()

    assert (await at(0))["status"] == "staged"
    assert (await at(0))["status"] == "pending_exists"

    # The pending one is decided; the same day still gets no second batch.
    await world.set("pending_operations", (await world.batches())[0]["id"], status="rejected")
    assert (await at(0))["status"] == "already_staged"

    # A day later a new batch; it waits; 73 hours on, the run rejects it as expired and stages the day's.
    assert (await at(24))["status"] == "staged"
    third = await at(24 + 73)
    assert (third["status"], third["expired"]) == ("staged", 1)
    batches = await world.batches()
    assert [b["status"] for b in batches] == ["rejected", "rejected", "pending"]
    assert batches[1]["result_data"] == {"auto_rejected": True, "reason": "expired"}

  async def test_a_batch_another_run_staged_first_is_already_staged(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.stage()

    async def not_seen_yet(session: AsyncSession, sql: str, **params: Any) -> list[Any]:
      return [] if "FROM pending_operations" in sql else await real(session, sql, **params)

    real = autopilot.read_rows
    monkeypatch.setattr(autopilot, "read_rows", not_seen_yet)
    assert await world.stage() == {"status": "already_staged", "expired": 0}
    assert len(await world.batches()) == 1

  async def test_falls_back_to_the_owner_when_the_person_who_chose_the_ladder_left_and_stages_nothing_without_one(self, world: CaseWorld) -> None:
    s, owner = world.session, str(world.user)
    assert await resolve_batch_owner(s, world.company, owner) == owner
    assert await resolve_batch_owner(s, world.company, str(uuid4())) == owner
    await world.run("ALTER TABLE company_members DISABLE TRIGGER USER")
    await world.run("DELETE FROM company_members WHERE company_id = :c", c=world.company)
    assert await resolve_batch_owner(s, world.company, owner) is None
    assert (await world.stage())["status"] == "no_owner"
    assert await world.batches() == []


class Logged:
  """The run's logger, recording (level, message, fields)."""

  def __init__(self) -> None:
    self.lines: list[tuple[str, str, dict[str, Any]]] = []

  def __getattr__(self, level: str) -> Any:
    return lambda message, **fields: self.lines.append((level, message, fields))


@pytest.fixture
def sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The run's own sessions are savepoints on the test's connection, committed as the worker commits them."""
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
  monkeypatch.setattr(autopilot, "AsyncSessionMaker", maker.begin)


async def seed_batch(
  w: CaseWorld, age: timedelta, *, company: UUID | None = None, status: str = "pending", kind: str = BATCH, batch_date: str = "2000-01-01"
) -> str:
  op_id = str(uuid4())
  await w.run(
    """INSERT INTO pending_operations (id, company_id, user_id, operation_type, status, title, params, created_at)
       VALUES (CAST(:id AS uuid), :c, :u, :kind, :status, 'x', jsonb_build_object('batch_date', CAST(:day AS text)), :at)""",
    id=op_id,
    c=company or w.company,
    u=w.user,
    kind=kind,
    status=status,
    day=batch_date,
    at=w.now - age,
  )
  return op_id


async def status_of(w: CaseWorld, op_id: str) -> str:
  return str((await w.session.execute(text("SELECT status FROM pending_operations WHERE id = CAST(:i AS uuid)"), {"i": op_id})).scalar_one())


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestRunLadderCron:
  @staticmethod
  async def cron(w: CaseWorld, *, capability: bool = True, **overrides: Any) -> dict[str, Any]:
    async def load_facts(_session: AsyncSession, _company_id: Any) -> CollectionsGateFacts:
      return w.facts(capability=capability)

    async def no_features(_connection: Any) -> None:
      return None

    return await run_ladder_cron(**{"env": LADDER_ENV, "now": lambda: w.now, "load_facts": load_facts, "provider_features": no_features, **overrides})

  async def test_does_nothing_at_all_while_the_ladder_or_collections_are_switched_off(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_session() -> Any:
      raise AssertionError("no query runs")

    monkeypatch.setattr(autopilot, "AsyncSessionMaker", no_session)
    for env in (ENV_ON, {**LADDER_ENV, "enabled": False}):
      summary = await self.cron(world, env=env)
      assert (summary["enabled"], summary["companies"]) == (False, 0)

  async def test_stages_for_a_company_whose_gates_say_yes_and_never_opens_a_case_or_acts_on_one(self, world: CaseWorld) -> None:
    assert await self.cron(world) == {
      "enabled": True,
      "companies": 1,
      "notReached": 0,
      "staged": 1,
      "empty": 0,
      "pendingExists": 0,
      "alreadyStaged": 0,
      "noOwner": 0,
      "expired": 0,
      "gated": 0,
      "failed": 0,
    }
    assert len(await world.batches()) == 1
    assert world.adapter.calls == []

  async def test_skips_a_company_whose_start_gates_say_no(self, world: CaseWorld) -> None:
    no_capability = await self.cron(world, capability=False)
    assert (no_capability["companies"], no_capability["gated"], no_capability["staged"]) == (1, 1, 0)
    off_pilot = await self.cron(world, env={**LADDER_ENV, "pilot": frozenset()})
    assert (off_pilot["gated"], off_pilot["staged"]) == (1, 0)
    assert await world.batches() == []

  async def test_reads_only_connections_that_are_active_with_the_ladder_staged(self, world: CaseWorld) -> None:
    await world.set("collection_connections", (await world.connection())["id"], ladder_mode="off")
    summary = await self.cron(world)
    assert (summary["companies"], summary["staged"]) == (0, 0)

  async def test_still_rejects_a_batch_left_waiting_72_hours_where_it_can_no_longer_be_approved_and_leaves_a_younger_one(self, world: CaseWorld) -> None:
    other = await insert_company(world.session, world.user, name="Annat AB")
    stale = await seed_batch(world, timedelta(hours=73))
    young = await seed_batch(world, timedelta(hours=20), company=other)
    other_kind = await seed_batch(world, timedelta(hours=100), kind="create_invoice")
    # Gated: the company's own staging never runs, but the sweep does.
    summary = await self.cron(world, capability=False)
    assert (summary["gated"], summary["staged"], summary["expired"]) == (1, 0, 1)
    assert [await status_of(world, op) for op in (stale, young, other_kind)] == ["rejected", "pending", "pending"]

  async def test_rejects_a_batch_on_the_third_daily_run_after_it_also_when_that_run_starts_seconds_short_of_72_hours(self, world: CaseWorld) -> None:
    other = await insert_company(world.session, world.user, name="Annat AB")
    third_run = await seed_batch(world, timedelta(hours=72) - timedelta(seconds=8))
    second_run = await seed_batch(world, timedelta(hours=48) - timedelta(seconds=8), company=other)
    assert (await self.cron(world, capability=False))["expired"] == 1
    assert [await status_of(world, op) for op in (third_run, second_run)] == ["rejected", "pending"]

  async def test_keeps_going_when_one_company_fails(self, world: CaseWorld) -> None:
    async def boom(_session: AsyncSession, _company_id: Any) -> CollectionsGateFacts:
      raise RuntimeError("boom")

    summary = await self.cron(world, load_facts=boom)
    assert (summary["companies"], summary["failed"], summary["staged"]) == (1, 1, 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestInsideTheRunBudget:
  """Three companies on the ladder; each one's turn takes a minute of the run's clock."""

  @pytest_asyncio.fixture(autouse=True)
  async def _three_companies(self, world: CaseWorld) -> None:
    # Stored out of order: the run must not depend on how the rows come back.
    others = [await insert_company(world.session, world.user, name=name) for name in ("B AB", "C AB")]
    for company in others:
      await insert_company_member(world.session, company, world.user, "owner")
    for company in sorted(others, reverse=True):
      await insert_connection(world.session, company, world.user)
    self.world = world
    self.companies = sorted([world.company, *others], key=str)
    self.visited: list[UUID] = []
    self.log = Logged()
    self.clock_ms = 0

  async def cron(self, deadline_ms: float | None = None) -> dict[str, Any]:
    async def gated(_session: AsyncSession, company_id: Any) -> CollectionsGateFacts:
      self.visited.append(company_id)
      self.clock_ms += 60_000
      return self.world.facts(capability=False)

    log: Any = self.log
    return await run_ladder_cron(env=LADDER_ENV, now=lambda: self.world.now, load_facts=gated, clock=lambda: self.clock_ms, log=log, deadline_ms=deadline_ms)

  async def test_stops_at_the_deadline_counts_the_companies_it_did_not_reach_and_reports_them_as_an_error(self) -> None:
    summary = await self.cron(120_000)
    assert self.visited == self.companies[:2]
    assert (summary["companies"], summary["gated"], summary["notReached"]) == (2, 2, 1)
    assert self.log.lines == [("error", "collections ladder ran out of time before every company was reached", {"notReached": 1, "reached": 2})]

  async def test_reaches_every_company_inside_the_default_budget_and_says_nothing(self) -> None:
    summary = await self.cron()
    assert LADDER_RUN_BUDGET_MS == 240_000
    assert self.visited == self.companies
    assert (summary["companies"], summary["notReached"]) == (3, 0)
    assert self.log.lines == []

  async def test_takes_the_companies_without_todays_batch_first_so_a_rerun_does_not_spend_its_time_on_the_staged_ones(self) -> None:
    first, second, third = self.companies
    # Today's batch, already approved: nothing more to do for the first company today.
    await seed_batch(self.world, timedelta(hours=1), company=first, status="committed", batch_date="2026-10-06")
    # Yesterday's, done: the third company still needs today's.
    await seed_batch(self.world, timedelta(hours=26), company=third, status="committed")
    summary = await self.cron(120_000)
    assert self.visited == [second, third]
    assert summary["notReached"] == 1

  async def test_runs_in_plain_order_when_the_order_lookup_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(session: AsyncSession, *_args: Any) -> Any:
      await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'down'; END $$"))

    monkeypatch.setattr(autopilot, "_recent_batches", refused)
    await self.cron()
    assert self.visited == self.companies
    assert self.log.lines == [("warning", "collections batch order lookup failed; companies run in plain order", {"error": "down"})]


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestTheJob:
  """The cron route's cases, through the job and the real settings, gate facts and catalogue."""

  @pytest_asyncio.fixture
  async def ladder(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> CaseWorld:
    monkeypatch.setattr(settings, "COLLECTIONS_ENABLED", "1")
    monkeypatch.setattr(settings, "COLLECTIONS_PILOT_COMPANIES", str(company))
    monkeypatch.setattr(settings, "COLLECTIONS_LADDER_ENABLED", "1")
    # The paid capability is the new company's trial.
    now = datetime.now(UTC)
    return await create_case_world(session, company, user.id, now=now, due_date=now.date() - timedelta(days=40), invoice_date=now.date() - timedelta(days=70))

  async def test_does_nothing_while_the_ladder_flag_is_off(self, ladder: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COLLECTIONS_LADDER_ENABLED", "")
    summary = await jobs.run_collections_ladder()
    assert (summary["enabled"], summary["companies"], summary["staged"]) == (False, 0, 0)
    assert await ladder.batches() == []

  async def test_stages_the_days_batch_for_review_and_hands_nothing_over(self, ladder: CaseWorld) -> None:
    summary = await jobs.run_collections_ladder()
    assert (summary["enabled"], summary["companies"], summary["staged"], summary["failed"]) == (True, 1, 1, 0)
    assert [(b["status"], b["user_id"], b["risk_level"]) for b in await ladder.batches()] == [("pending", str(ladder.user), "high")]
    cases = (await ladder.session.execute(text("SELECT count(*) FROM collection_cases WHERE company_id = :c"), {"c": ladder.company})).scalar_one()
    assert cases == 0
