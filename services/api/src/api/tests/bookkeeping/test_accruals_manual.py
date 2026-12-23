"""Port of src/lib/bookkeeping/accruals/__tests__/manual.test.ts (24 cases) against real rows, with the account rules its
creating cases read through read_accrual_room too (what other plans have left, the origin's cap, the ingående balans, the
refusals), and one plan created, posted and undone through the engine.

The TS mocked createAccrualSchedule and cancelSchedules; the cases that assert what those are handed replace them here
as well. "Reads the other plans on the balance account and in the direction of this one" asserted the query's filters:
here a plan the other way and one on another account leave the room as it is.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import accruals_manual
from api.bookkeeping.accruals_manual import cancel_manual_schedule, cancel_manual_schedules_for_origin, create_manual_accrual_schedule, read_accrual_room
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Ledger:
  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session = session
    self.s = s
    self.number = 0

  async def entry(self, day: str, lines: list[tuple[str, int, int]], *, source: str = "import", status: str = "posted") -> str:
    self.number += 1
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    entry_id = await scalar(
      self.session,
      """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date,
         description, source_type, status, committed_at)
         VALUES (:u, :c, :p, 'S', :n, :d, 'Försäkring', :src, :st, now()) RETURNING id::text""",
      u=self.s.user_id,
      c=self.s.company_id,
      p=self.s.fiscal_period_id,
      n=self.number,
      d=date.fromisoformat(day),
      src=source,
      st=status,
    )
    for account, debit, credit in lines:
      await self.session.execute(
        text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (CAST(:e AS uuid), :a, :d, :k)"),
        {"e": entry_id, "a": account, "d": debit, "k": credit},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return entry_id

  async def plan(
    self,
    months: list[tuple[str, int, str]],
    *,
    status: str = "active",
    direction: str = "expense",
    balance: str = "1730",
    manual: bool = False,
    origin: str | None = None,
  ) -> str:
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    schedule = await scalar(
      self.session,
      """INSERT INTO accrual_schedules (user_id, company_id, direction, source_kind, supplier_invoice_id, invoice_id,
         balance_account, target_account, total_amount, origin_journal_entry_id, period_start, period_end, months, posting_floor_date, status, description)
         VALUES (:u, :c, :dir, :kind, CAST(:si AS uuid), CAST(:inv AS uuid), :bal, '6310', :t, CAST(:origin AS uuid), DATE '2026-01-01', DATE '2026-12-31', :n,
         DATE '2026-01-01', :st, 'x') RETURNING id::text""",
      u=self.s.user_id,
      c=self.s.company_id,
      dir=direction,
      kind="manual" if manual else "invoice",
      si=str(uuid4()) if direction == "expense" and not manual else None,
      inv=None if direction == "expense" or manual else str(uuid4()),
      bal=balance,
      origin=origin,
      t=sum(m[1] for m in months),
      n=len(months),
      st=status,
    )
    for month, amount, state in months:
      await self.session.execute(
        text("""INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status, journal_entry_id)
                VALUES (:u, :c, CAST(:s AS uuid), :m, :a, :st, CASE WHEN :st = 'posted' THEN gen_random_uuid() END)"""),
        {"u": self.s.user_id, "c": self.s.company_id, "s": schedule, "m": date.fromisoformat(month), "a": amount, "st": state},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return schedule

  async def room(self, **input_: Any) -> Any:
    return await read_accrual_room(self.session, UUID(str(self.s.company_id)), {"direction": "expense", "balance_account": "1730", **input_})

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.s.company_id, user_id=self.s.user_id, log=structlog.get_logger("test"))

  async def create(self, *, dry_run: bool = True, **input_: Any) -> OperationOutcome:
    """INPUT of the TS: the six months left of the insurance, 6 000 kr."""
    values = {
      "direction": "expense",
      "amount_sek": Decimal(6000),
      "balance_account": "1730",
      "target_account": "6310",
      "period_start": "2026-07-01",
      "months": 6,
      "description": "Företagsförsäkring",
      **input_,
    }
    return await create_manual_accrual_schedule(self.ctx, values, dry_run=dry_run)


@pytest_asyncio.fixture
async def ledger(session: AsyncSession) -> Ledger:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1710", "1730", "1790", "1930", "2099", "2970", "2990", "3041", "6310")
  return Ledger(session, s)


async def insurance(ledger: Ledger) -> str:
  """Fortnox booked a 12 000 kr annual insurance on 1730 in January and dissolved January to June."""
  origin = await ledger.entry("2026-01-10", [("1730", 12000, 0), ("1930", 0, 12000)])
  for month in range(1, 7):
    await ledger.entry(f"2026-{month:02d}-28", [("6310", 1000, 0), ("1730", 0, 1000)])
  return origin


class TestReadAccrualRoom:
  async def test_answers_what_remains_for_the_dialog_prefill(self, ledger: Ledger) -> None:
    outcome = await ledger.room(origin_journal_entry_id=await insurance(ledger))
    assert outcome.ok
    assert outcome.data == {
      "balance_account": "1730",
      "direction": "expense",
      "deferral": True,
      "ledger_balance_sek": 6000,
      "planned_sek": 0,
      "origin_amount_sek": 12000,
      "available_sek": 6000,
    }

  async def test_answers_no_room_for_an_upplupen_post(self, ledger: Ledger) -> None:
    outcome = await ledger.room(direction="revenue", balance_account="1790")
    assert outcome.ok
    assert outcome.data["deferral"] is False
    assert outcome.data["available_sek"] is None


class TestWhatTheRoomReads:
  async def test_subtracts_the_months_other_active_plans_in_the_direction_have_not_posted(self, ledger: Ledger) -> None:
    origin = await insurance(ledger)
    await ledger.plan([("2026-07-01", 1500, "pending"), ("2026-06-01", 700, "posted")])
    await ledger.plan([("2026-08-01", 900, "pending")], status="cancelled")
    await ledger.plan([("2026-08-01", 800, "pending")], direction="revenue")
    data = (await ledger.room(origin_journal_entry_id=origin)).data
    assert (data["planned_sek"], data["available_sek"]) == (1500, 4500)

  async def test_never_allows_more_than_the_origin_put_there_nor_less_than_zero(self, ledger: Ledger) -> None:
    await insurance(ledger)
    small = await ledger.entry("2026-03-01", [("1730", 500, 0), ("1930", 0, 500)])
    assert (await ledger.room(origin_journal_entry_id=small)).data["available_sek"] == 500
    await ledger.plan([("2026-07-01", 9000, "pending")])
    assert (await ledger.room(origin_journal_entry_id=small)).data["available_sek"] == 0

  async def test_reads_a_forutbetald_intakt_on_29xx_as_a_credit_balance(self, ledger: Ledger) -> None:
    origin = await ledger.entry("2026-02-01", [("1930", 900, 0), ("2970", 0, 900)])
    data = (await ledger.room(direction="revenue", balance_account="2970", origin_journal_entry_id=origin)).data
    assert (data["ledger_balance_sek"], data["available_sek"]) == (900, 900)

  async def test_without_an_origin_takes_the_ingaende_balans_through_the_plans_first_month(self, ledger: Ledger) -> None:
    refused = await ledger.room(period_start="2026-07-01")
    assert (refused.ok, refused.code, refused.details) == (False, "ACCRUAL_OPENING_BALANCE_MISSING", {"balance_account": "1730"})
    await ledger.entry("2026-01-01", [("1730", 4000, 0), ("2099", 0, 4000)], source="opening_balance")
    data = (await ledger.room(period_start="2026-01-15")).data
    assert (data["origin_amount_sek"], data["available_sek"]) == (4000, 4000)

  async def test_refuses_an_origin_that_does_not_stand_or_put_nothing_on_the_account(self, ledger: Ledger) -> None:
    reversed_ = await ledger.entry("2026-02-01", [("1730", 100, 0), ("1930", 0, 100)], status="reversed")
    draft = await ledger.entry("2026-02-01", [("1730", 100, 0), ("1930", 0, 100)], status="draft")
    elsewhere = await ledger.entry("2026-02-01", [("6310", 100, 0), ("1930", 0, 100)])
    credit = await ledger.entry("2026-02-01", [("1930", 100, 0), ("1730", 0, 100)])
    codes = [(await ledger.room(origin_journal_entry_id=e)).code for e in (reversed_, draft, elsewhere, credit)]
    assert codes == ["ACCRUAL_ORIGIN_REVERSED", "ACCRUAL_ORIGIN_NOT_FOUND", "ACCRUAL_ORIGIN_ACCOUNT_MISSING", "ACCRUAL_ORIGIN_ACCOUNT_MISSING"]

  async def test_refuses_an_account_that_is_no_interim_account(self, ledger: Ledger) -> None:
    assert (await ledger.room(balance_account="1930")).code == "ACCRUAL_BALANCE_ACCOUNT_INVALID"

  async def test_answers_accrual_room_failed_when_a_read_fails(self, ledger: Ledger) -> None:
    outcome = await ledger.room(origin_journal_entry_id="not-a-uuid")
    assert (outcome.ok, outcome.code) == (False, "ACCRUAL_ROOM_FAILED")
    assert outcome.error is not None


def refusal(outcome: OperationOutcome) -> tuple[bool, str | None]:
  return outcome.ok, outcome.code


def previewed(outcome: OperationOutcome, *keys: str) -> list[Any]:
  assert outcome.ok, outcome
  assert outcome.dry_run
  return [outcome.preview[key] for key in keys]


class TestCreateWhatRemainsOnTheAccount:
  async def test_previews_the_remaining_months_of_a_migrated_plan_and_writes_nothing(self, ledger: Ledger) -> None:
    origin = await insurance(ledger)
    outcome = await ledger.create(origin_journal_entry_id=origin)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    installments = outcome.preview.pop("installments")
    assert outcome.preview == {
      "direction": "expense",
      "sourceKind": "manual",
      "balanceAccount": "1730",
      "targetAccount": "6310",
      "totalAmountSek": 6000,
      "periodStart": "2026-07-01",
      "periodEnd": "2026-12-31",
      "description": "Företagsförsäkring",
      "origin_journal_entry_id": origin,
      "posting_floor_date": "2026-01-10",
      "available_sek": 6000,
      "ledger_balance_sek": 6000,
      "planned_sek": 0,
    }
    assert installments == [{"period_month": f"2026-{month:02d}-01", "amount": 1000} for month in range(7, 13)]
    assert await scalar(ledger.session, "SELECT count(*) FROM accrual_schedules WHERE company_id = :c", c=ledger.s.company_id) == 0

  async def test_refuses_the_full_original_amount_once_months_are_dissolved(self, ledger: Ledger) -> None:
    outcome = await ledger.create(origin_journal_entry_id=await insurance(ledger), amount_sek=Decimal(12000), period_start="2026-01-01", months=12)
    assert refusal(outcome) == (False, "ACCRUAL_BALANCE_EXCEEDED")
    assert outcome.details == {"balance_account": "1730", "available_sek": 6000, "ledger_balance_sek": 6000, "planned_sek": 0, "origin_amount_sek": 12000}
    assert outcome.message_sv == (
      "Det finns 6\xa0000,00 kr kvar att periodisera på 1730. Ange det belopp som återstår och den första månad som inte redan är upplöst: "
      + "en månad som redan bokförts, här eller i ett tidigare system, får inte bokföras igen."
    )

  async def test_subtracts_the_months_other_active_plans_on_the_same_account_have_not_posted_yet(self, ledger: Ledger) -> None:
    origin = await insurance(ledger)
    await ledger.plan([("2026-07-01", 1000, "pending"), ("2026-08-01", 1000, "pending"), ("2026-06-01", 1000, "posted")])
    outcome = await ledger.create(origin_journal_entry_id=origin)
    assert refusal(outcome) == (False, "ACCRUAL_BALANCE_EXCEEDED")
    assert (outcome.details["available_sek"], outcome.details["planned_sek"]) == (4000, 2000)

  async def test_reads_the_other_plans_on_the_balance_account_and_in_the_direction_of_this_one(self, ledger: Ledger) -> None:
    origin = await insurance(ledger)
    await ledger.plan([("2026-07-01", 1000, "pending")], direction="revenue")
    await ledger.plan([("2026-07-01", 1000, "pending")], balance="1710")
    assert previewed(await ledger.create(origin_journal_entry_id=origin), "available_sek", "planned_sek") == [6000, 0]

  async def test_never_allows_more_than_the_origin_put_on_the_account(self, ledger: Ledger) -> None:
    origin = await ledger.entry("2026-01-10", [("1730", 12000, 0), ("1930", 0, 12000)])
    await ledger.entry("2026-01-11", [("1730", 38000, 0), ("1930", 0, 38000)])
    outcome = await ledger.create(origin_journal_entry_id=origin, amount_sek=Decimal("12000.01"))
    assert refusal(outcome) == (False, "ACCRUAL_BALANCE_EXCEEDED")
    assert outcome.details["available_sek"] == 12000

  async def test_reads_a_forutbetald_intakt_on_29xx_as_a_credit_balance(self, ledger: Ledger) -> None:
    origin = await ledger.entry("2026-01-10", [("1930", 3000, 0), ("2970", 0, 3000)])
    outcome = await ledger.create(
      origin_journal_entry_id=origin, direction="revenue", balance_account="2970", target_account="3041", amount_sek=Decimal(3000), months=3
    )
    assert previewed(outcome, "available_sek") == [3000]


class TestCreateTheOrigin:
  async def test_refuses_a_reversed_origin(self, ledger: Ledger) -> None:
    origin = await ledger.entry("2026-01-10", [("1730", 12000, 0), ("1930", 0, 12000)], status="reversed")
    assert refusal(await ledger.create(origin_journal_entry_id=origin)) == (False, "ACCRUAL_ORIGIN_REVERSED")

  async def test_answers_404_for_a_missing_or_unposted_origin(self, ledger: Ledger) -> None:
    draft = await ledger.entry("2026-01-10", [("1730", 12000, 0), ("1930", 0, 12000)], status="draft")
    for origin in (str(uuid4()), draft):
      assert refusal(await ledger.create(origin_journal_entry_id=origin)) == (False, "ACCRUAL_ORIGIN_NOT_FOUND")

  async def test_refuses_an_origin_that_put_nothing_on_the_balance_account(self, ledger: Ledger) -> None:
    outcome = await ledger.create(origin_journal_entry_id=await insurance(ledger), balance_account="1710")
    assert refusal(outcome) == (False, "ACCRUAL_ORIGIN_ACCOUNT_MISSING")
    assert outcome.details == {"balance_account": "1710"}

  async def test_treats_an_ingaende_balans_picked_as_the_origin_as_the_ib_no_origin_link(self, ledger: Ledger) -> None:
    ib = await ledger.entry("2026-01-01", [("1730", 12000, 0), ("2099", 0, 12000)], source="opening_balance")
    outcome = await ledger.create(origin_journal_entry_id=ib)
    assert previewed(outcome, "origin_journal_entry_id", "posting_floor_date") == [None, "2026-01-01"]

  async def test_without_an_origin_a_deferral_takes_the_ingaende_balans_same_date_verifikat_added_up(self, ledger: Ledger) -> None:
    await ledger.entry("2026-01-01", [("1730", 9000, 0), ("2099", 0, 9000)], source="opening_balance")
    await ledger.entry("2026-01-01", [("1730", 3000, 0), ("2099", 0, 3000)], source="opening_balance")
    outcome = await ledger.create(amount_sek=Decimal(12000), period_start="2026-01-01", months=12)
    assert previewed(outcome, "origin_journal_entry_id", "posting_floor_date", "available_sek") == [None, "2026-01-01", 12000]

  async def test_without_an_origin_or_an_ingaende_balans_a_deferral_is_refused(self, ledger: Ledger) -> None:
    await insurance(ledger)
    assert refusal(await ledger.create()) == (False, "ACCRUAL_OPENING_BALANCE_MISSING")

  async def test_an_upplupen_kostnad_needs_no_origin_no_ingaende_balans_and_no_room(self, ledger: Ledger) -> None:
    outcome = await ledger.create(balance_account="2990", amount_sek=Decimal(900), months=3)
    assert previewed(outcome, "available_sek", "ledger_balance_sek", "planned_sek", "posting_floor_date") == [None, None, None, "2026-07-01"]


class TestCreateInputRules:
  async def test_refuses_a_target_account_outside_the_result_classes(self, ledger: Ledger) -> None:
    assert refusal(await ledger.create(target_account="1930")) == (False, "ACCRUAL_TARGET_ACCOUNT_INVALID")

  async def test_refuses_an_end_before_the_first_month_and_an_amount_below_one_ore_a_month(self, ledger: Ledger) -> None:
    assert refusal(await ledger.create(months=None, period_end="2026-06-30")) == (False, "ACCRUAL_PERIOD_REQUIRED")
    assert refusal(await ledger.create(months=None)) == (False, "ACCRUAL_PERIOD_REQUIRED")
    assert refusal(await ledger.create(amount_sek=Decimal("0.05"))) == (False, "ACCRUAL_AMOUNT_INVALID")
    assert refusal(await ledger.create(amount_sek=Decimal(0))) == (False, "ACCRUAL_AMOUNT_INVALID")

  @pytest.mark.parametrize(
    ("period", "end"),
    [
      ({"period_start": "2026-07-15", "months": 1}, "2026-07-31"),
      ({"period_start": "2026-11-01", "months": 4}, "2027-02-28"),
      ({"period_start": "2026-07-01", "months": 24}, "2028-06-30"),
      ({"period_start": "2026-07-01", "months": 2, "period_end": "2026-12-05"}, "2026-12-31"),
    ],
  )
  async def test_the_period_runs_from_the_first_month_to_the_end_of_the_last(self, ledger: Ledger, period: dict[str, Any], end: str) -> None:
    assert previewed(await ledger.create(balance_account="2990", **period), "periodEnd") == [end]

  async def test_creates_the_plan_through_the_accrual_service_with_the_origin_as_posting_floor(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = await insurance(ledger)
    created = replace(monkeypatch, accruals_manual, "create_accrual_schedule", returns={"id": "schedule-1", "source_kind": "manual"})
    outcome = await ledger.create(origin_journal_entry_id=origin, dry_run=False, dimensions={"6": "P1"})
    assert (outcome.ok, outcome.created, outcome.data["id"]) == (True, True, "schedule-1")
    (_, company_id, user_id, spec) = created.args[0]
    assert (company_id, user_id) == (ledger.s.company_id, ledger.s.user_id)
    assert (spec.source_kind, spec.balance_account, spec.target_account, spec.total_amount_sek) == ("manual", "1730", "6310", 6000)
    assert (spec.period_start, spec.period_end, spec.dimensions) == ("2026-07-01", "2026-12-31", {"6": "P1"})
    assert created.kwargs[0] == {"origin_journal_entry_id": origin, "posting_floor_date": "2026-01-10"}


MONTHS = [("2026-08-01", 1000, "posted"), ("2026-07-01", 1000, "posted"), ("2026-09-01", 1000, "pending")]


def cancelling(monkeypatch: pytest.MonkeyPatch, result: CancelSchedulesResult | None = None) -> Calls:
  return replace(monkeypatch, accruals_manual, "cancel_schedules", returns=result or CancelSchedulesResult(1, 2, 0))


class TestCancelManualSchedule:
  async def test_answers_404_for_an_unknown_plan_and_refuses_an_invoice_plan(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancelling(monkeypatch)
    assert refusal(await cancel_manual_schedule(ledger.ctx, str(uuid4()), dry_run=False)) == (False, "ACCRUAL_NOT_FOUND")
    invoice_plan = await ledger.plan(MONTHS)
    assert refusal(await cancel_manual_schedule(ledger.ctx, invoice_plan, dry_run=False)) == (False, "ACCRUAL_CANCEL_NOT_MANUAL")
    assert calls.args == []

  async def test_refuses_a_plan_already_cancelled_and_reports_a_failed_read(self, ledger: Ledger) -> None:
    cancelled = await ledger.plan(MONTHS, manual=True, status="cancelled")
    outcome = await cancel_manual_schedule(ledger.ctx, cancelled, dry_run=False)
    assert (*refusal(outcome), outcome.details) == (False, "ACCRUAL_NOT_ACTIVE", {"currentStatus": "cancelled"})
    assert refusal(await cancel_manual_schedule(ledger.ctx, "not-a-uuid", dry_run=False)) == (False, "ACCRUAL_CANCEL_FAILED")

  async def test_previews_the_months_it_cancels_and_reverses_without_writing(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancelling(monkeypatch)
    schedule_id = await ledger.plan(MONTHS, manual=True)
    preview = (await cancel_manual_schedule(ledger.ctx, schedule_id, dry_run=True)).preview
    assert (preview["accrual_schedule_id"], preview["balance_account"], preview["cancel_months"]) == (schedule_id, "1730", ["2026-09-01"])
    assert [(m["period_month"], m["amount"]) for m in preview["reverse_months"]] == [("2026-07-01", 1000), ("2026-08-01", 1000)]
    assert all(m["journal_entry_id"] for m in preview["reverse_months"])
    assert preview["reversed_amount"] == 2000
    assert calls.args == []

  async def test_undoes_the_plan_through_the_shared_cancel_steps_stornoes_dated_today(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancelling(monkeypatch)
    schedule_id = await ledger.plan(MONTHS, manual=True)
    outcome = await cancel_manual_schedule(ledger.ctx, schedule_id, dry_run=False, today="2026-11-07")
    assert outcome == OperationOutcome(
      ok=True, data={"accrual_schedule_id": schedule_id, "status": "cancelled", "cancelled_months": 1, "reversed_entries": 2, "failed_reversals": 0}
    )
    assert [s["id"] for s in calls.args[0][3]] == [schedule_id]
    assert calls.kwargs[0] == {"reversal_date": "2026-11-07", "failure_prefix": "Storno vid ångrad periodisering misslyckades"}

  async def test_keeps_the_plan_active_with_a_warning_when_a_storno_fails(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    cancelling(monkeypatch, CancelSchedulesResult(0, 1, 1))
    outcome = await cancel_manual_schedule(ledger.ctx, await ledger.plan(MONTHS, manual=True), dry_run=False)
    assert (outcome.ok, outcome.data["status"], outcome.data["failed_reversals"]) == (True, "active", 1)
    assert outcome.warnings == [
      {
        "code": "ACCRUAL_CANCEL_INCOMPLETE",
        "message_sv": "1 bokförda månader kunde inte vändas, så periodiseringen är fortfarande aktiv. Se felet på månaderna och försök igen.",
        "message_en": "1 posted months could not be reversed, so the schedule is still active. See the error on the months and try again.",
      }
    ]


class TestCancelManualSchedulesForOrigin:
  async def test_cancels_the_manual_plans_of_a_reversed_origin_on_the_storno_date(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancelling(monkeypatch)
    origin = await insurance(ledger)
    mine = await ledger.plan(MONTHS, manual=True, origin=origin)
    await ledger.plan(MONTHS, manual=True)
    await ledger.plan(MONTHS, origin=origin)
    await ledger.plan(MONTHS, manual=True, origin=origin, status="cancelled")
    result = await cancel_manual_schedules_for_origin(ledger.session, ledger.s.company_id, ledger.s.user_id, origin, reversal_date="2026-11-07")
    assert result == CancelSchedulesResult(1, 2, 0)
    assert [s["id"] for s in calls.args[0][3]] == [mine]
    assert calls.kwargs[0] == {"reversal_date": "2026-11-07", "failure_prefix": "Storno när ursprungsverifikatet vändes misslyckades"}

  async def test_does_nothing_when_the_verifikat_is_no_plans_origin(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancelling(monkeypatch)
    result = await cancel_manual_schedules_for_origin(ledger.session, ledger.s.company_id, ledger.s.user_id, await insurance(ledger))
    assert result == CancelSchedulesResult(0, 0, 0)
    assert calls.args == []


class TestAPlanFromStartToUndo:
  async def test_the_posted_months_leave_the_account_and_the_undo_puts_them_back(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_engine_owner_stubs(monkeypatch)
    origin = await insurance(ledger)
    created = await ledger.create(origin_journal_entry_id=origin, dry_run=False)
    assert created.ok, created
    states = (
      await ledger.session.execute(
        text("SELECT status, count(*) FROM accrual_schedule_installments WHERE schedule_id = CAST(:s AS uuid) GROUP BY 1"), {"s": created.data["id"]}
      )
    ).all()
    # Every month begun by now is posted: 1730 holds what is still planned, and nothing more can be spread.
    room = (await ledger.room(origin_journal_entry_id=origin)).data
    posted = dict(states).get("posted", 0)
    assert posted > 0
    assert (room["ledger_balance_sek"], room["planned_sek"], room["available_sek"]) == (6000 - 1000 * posted, 6000 - 1000 * posted, 0)

    undone = await cancel_manual_schedule(ledger.ctx, created.data["id"], dry_run=False, today="2026-12-31")
    assert undone.data == {
      "accrual_schedule_id": created.data["id"],
      "status": "cancelled",
      "cancelled_months": 6 - posted,
      "reversed_entries": posted,
      "failed_reversals": 0,
    }
    assert (await ledger.room(origin_journal_entry_id=origin)).data["available_sek"] == 6000
