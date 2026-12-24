"""Port of src/lib/salary/__tests__/salary-entries.engine-input.test.ts (6 cases).

Posting port, step 2c: what the salary run producer hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/salary_entries.engine-input.json, its content unchanged), taken before the
producer went through the port. A run posts as a set of 1 to 4 verifikat through create_journal_entries (kept real):
every create_draft_entry, commit_entry and cancel_draft_entry call is recorded in the order it was made, with every
argument. The failure scenarios pin the set's all-or-nothing behaviour: a draft refused on voucher 2 cancels voucher 1's
draft and commits nothing; a commit failure on voucher 2 leaves voucher 1 posted and cancels the drafts from voucher 2 on.

The chart, the cash account, the verifikat an interrupted attempt left and the business events are real rows; only the
engine's three calls and its period lookup are replaced, as in the TS. The adopted verifikat's id is a UUID here, recorded
as the fixture's 'je-posted-1'.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine, posting_port
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.js_json import js_stringify, to_js_value
from api.salary import salary_entries
from api.salary.salary_entries import build_salary_run_entry_lines, create_salary_run_entries, salary_run_business_event
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.engine_input import event_inserts, record_engine_call, seed_recorded_company
from api.tests.salary.conftest import count
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "salary_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
EMPLOYEE_A = "00000000-0000-4000-8000-00000000e001"
EMPLOYEE_B = "00000000-0000-4000-8000-00000000e002"
POSTED_ENTRY = "00000000-0000-4000-8000-00000000b001"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def run_id_of(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def line_item(item_type: str, amount: float, account: str | None = None, *, net: bool = False, gross: bool = False) -> dict[str, Any]:
  return {"item_type": item_type, "amount": amount, "account_number": account, "is_net_deduction": net, "is_gross_deduction": gross}


def employee(**overrides: Any) -> dict[str, Any]:
  return {
    "employee_id": EMPLOYEE_A,
    "employment_type": "employee",
    "personnel_category": "tjansteman",
    "gross_salary": 30000,
    "tax_withheld": 7000,
    "net_salary": 23000,
    "avgifter_amount": 9426,
    "avgifter_rate": 0.3142,
    "avgifter_basis": 30000,
    "avgifter_category": "standard",
    "vacation_accrual": 0,
    "vacation_accrual_avgifter": 0,
    "line_items": [line_item("monthly_salary", 30000)],
    **overrides,
  }


def salary_run(index: int, employees: list[dict[str, Any]]) -> dict[str, Any]:
  return {
    "id": run_id_of(index),
    "period_year": 2026,
    "period_month": 6,
    "payment_date": "2026-06-25",
    "voucher_series": "L",
    "total_gross": sum(e["gross_salary"] for e in employees),
    "calculation_params": {"slpRate": 0.2426},
    "employees": employees,
  }


def two_vouchers(index: int) -> dict[str, Any]:
  """One tjänsteman: lön and arbetsgivaravgifter, two verifikat."""
  return salary_run(index, [employee()])


def four_vouchers(index: int) -> dict[str, Any]:
  """An arbetare with a project bag and a tjänsteman with löneväxling: all four verifikat."""
  return salary_run(
    index,
    [
      employee(
        personnel_category="arbetare",
        gross_salary=32000,
        tax_withheld=7600,
        net_salary=24400,
        avgifter_amount=10054.4,
        avgifter_basis=32000,
        vacation_accrual=3840,
        vacation_accrual_avgifter=1206.53,
        default_dimensions={"6": "P100"},
        line_items=[line_item("monthly_salary", 32000)],
      ),
      employee(
        employee_id=EMPLOYEE_B,
        gross_salary=44000,
        tax_withheld=11000,
        net_salary=32550,
        avgifter_amount=13824.8,
        avgifter_basis=44000,
        vacation_accrual=4800,
        vacation_accrual_avgifter=1508.16,
        default_dimensions={"1": "KS01"},
        line_items=[
          line_item("monthly_salary", 42000),
          line_item("bonus", 5000),
          line_item("gross_deduction_pension", -3000, "7412", gross=True),
          line_item("net_deduction_union", -450, net=True),
        ],
      ),
    ],
  )


# refuse_draft / fail_commit: the voucher the engine refuses, by description suffix. already_posted: the salary voucher
# an interrupted attempt posted.
SCENARIOS: list[dict[str, Any]] = [
  {"name": "two vouchers: one tjänsteman, lön and arbetsgivaravgifter", "run": two_vouchers(0)},
  {"name": "four vouchers: an arbetare with a project bag and a tjänsteman with löneväxling", "run": four_vouchers(1)},
  {
    "name": "one voucher: an F-skatt payee, no avgifter",
    "run": salary_run(2, [employee(avgifter_amount=0, avgifter_basis=0, avgifter_category=None, tax_withheld=0, net_salary=30000)]),
  },
  {
    "name": "a resumed booking: the salary voucher an interrupted attempt posted is adopted, the rest are posted",
    "run": four_vouchers(3),
    "already_posted": True,
  },
  {
    "name": "a draft refused on voucher 2: voucher 1 is cancelled and nothing is committed",
    "run": four_vouchers(4),
    "refuse_draft": ": Arbetsgivaravgifter",
  },
  {
    "name": "a commit failure on voucher 2: voucher 1 stays posted, the drafts from voucher 2 on are cancelled",
    "run": four_vouchers(5),
    "fail_commit": ": Arbetsgivaravgifter",
  },
]


async def seed_company(session: AsyncSession) -> None:
  await seed_recorded_company(session, COMPANY, USER)
  await session.execute(
    text("""
      INSERT INTO cash_accounts (company_id, ledger_account, currency, is_primary, enabled, source)
      SELECT :c, '1930', 'SEK', true, true, 'manual' WHERE NOT EXISTS (SELECT 1 FROM cash_accounts WHERE company_id = :c)
    """),
    {"c": COMPANY},
  )


async def seed_posted_salary_voucher(session: AsyncSession, run: dict[str, Any]) -> None:
  """The posted salary verifikat an interrupted attempt left, as the resume lookup reads it."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  inserted = await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                   source_type, source_id, status)
      VALUES (:id, :c, :u, :p, 1, 'L', DATE '2026-06-25', 'Lön 2026-06', 'salary_payment', :run, 'posted') ON CONFLICT DO NOTHING RETURNING id
    """),
    {"id": POSTED_ENTRY, "c": COMPANY, "u": USER, "p": PERIOD, "run": run["id"]},
  )
  if inserted.first() is not None:
    for line in build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["salaryLines"]:
      await session.execute(
        text("""
          INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, dimensions)
          VALUES (:e, :a, :d, :k, CAST(:dims AS jsonb))
        """),
        {
          "e": POSTED_ENTRY,
          "a": line["account_number"],
          "d": line["debit_amount"],
          "k": line["credit_amount"],
          "dims": json.dumps(line.get("dimensions") or {}),
        },
      )
  await session.execute(text("SET LOCAL session_replication_role = origin"))


class RecordedEngine:
  """The engine's drafting, committing and cancelling, recorded; the scenario's voucher refused."""

  def __init__(self, scenario: dict[str, Any]) -> None:
    self.scenario = scenario
    self.calls: list[list[Any]] = []
    self.drafts: dict[str, dict[str, Any]] = {}

  def _record(self, name: str, args: tuple[Any, ...]) -> None:
    self.calls.append([name, *record_engine_call(list(args))])

  async def create_draft_entry(self, *args: Any) -> dict[str, Any]:
    self._record("createDraftEntry", args)
    description = args[3]["description"]
    if "refuse_draft" in self.scenario and description.endswith(self.scenario["refuse_draft"]):
      raise RuntimeError(f"draft refused: {description}")
    draft_id = f"je-{len(self.drafts) + 1}"
    self.drafts[draft_id] = args[3]
    return {**args[3], "id": draft_id, "status": "draft", "voucher_number": 0}

  async def commit_entry(self, *args: Any) -> dict[str, Any]:
    self._record("commitEntry", args)
    description = self.drafts[args[3]]["description"]
    if "fail_commit" in self.scenario and description.endswith(self.scenario["fail_commit"]):
      raise RuntimeError(f"commit failed: {description}")
    return {"id": args[3], "status": "posted", "voucher_number": 100 + len(self.drafts)}

  async def cancel_draft_entry(self, *args: Any) -> dict[str, Any]:
    self._record("cancelDraftEntry", args)
    return {"id": args[3], "status": "cancelled"}

  def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("create_draft_entry", "commit_entry", "cancel_draft_entry"):
      monkeypatch.setattr(engine, name, getattr(self, name))


@pytest.fixture(autouse=True)
def open_period(monkeypatch: pytest.MonkeyPatch) -> None:
  async def find_fiscal_period(*_: Any) -> str:
    return PERIOD

  monkeypatch.setattr(salary_entries, "find_fiscal_period", find_fiscal_period)


def _entry_id(entry: dict[str, Any] | None) -> str | None:
  return None if entry is None else "je-posted-1" if entry["id"] == POSTED_ENTRY else entry["id"]


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  await seed_company(session)
  out: list[dict[str, Any]] = []
  for scenario in SCENARIOS:
    if scenario.get("already_posted"):
      await seed_posted_salary_voucher(session, scenario["run"])
    recorder = RecordedEngine(scenario)
    recorder.install(monkeypatch)
    connection = (await session.connection()).sync_connection
    outcome: dict[str, Any]
    with event_inserts(connection) as inserts:
      try:
        entries = await create_salary_run_entries(session, COMPANY, USER, scenario["run"])
        outcome = {slot: _entry_id(entry) for slot, entry in entries.items()}
      except (RuntimeError, BookkeepingDatabaseError) as err:
        outcome = {"error": str(err)}
    calls = json.loads(js_stringify(to_js_value(recorder.calls)) or "null")
    out.append({"name": scenario["name"], "calls": calls, "outcome": outcome, "event_inserts": len(inserts)})
  return out


def recorded(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: r[k] for k in ("name", "calls", "outcome")} for r in runs]


async def run_event(session: AsyncSession, index: int) -> dict[str, Any]:
  rows = await session.execute(
    text("SELECT *, id::text AS event_id, party_id::text AS party, subject_id::text AS subject FROM business_events WHERE company_id = :c AND subject_id = :r"),
    {"c": COMPANY, "r": run_id_of(index)},
  )
  (event,) = rows.mappings().all()
  return dict(event)


class TestSalaryRunEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, monkeypatch)
    assert recorded(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [r["event_inserts"] for r in runs] == [0] * len(SCENARIOS)
    # Not vacuous: calls in every scenario, and every draft of the set before its first commit.
    for run in runs:
      kinds = [call[0] for call in run["calls"]]
      assert kinds, run["name"]
      if "commitEntry" in kinds:
        assert "createDraftEntry" not in kinds[kinds.index("commitEntry") :], run["name"]

  async def test_with_posting_events_shadow_hands_the_engine_the_same_calls_every_draft_with_only_the_runs_one_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, monkeypatch)
    for index, (run, before) in enumerate(zip(shadow, off, strict=True)):
      assert run["outcome"] == before["outcome"], run["name"]
      assert run["event_inserts"] == 1, run["name"]
      event_id = (await run_event(session, index))["event_id"]
      assert UUID_RE.fullmatch(event_id)
      link = {"businessEvent": {"id": event_id, "role": "produced", "onFailure": "log"}}
      expected = [["createDraftEntry", 5, *call[2:], link] if call[0] == "createDraftEntry" else call for call in before["calls"]]
      assert run["calls"] == expected, run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_calls(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, monkeypatch)
    assert recorded(refused) == recorded(off)
    # The write was tried once per run, and refused.
    assert [r["event_inserts"] for r in refused] == [1] * len(SCENARIOS)
    assert await count(session, "SELECT count(*) FROM business_events WHERE company_id = :c", c=COMPANY) == 0

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_run_before_its_first_draft(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, monkeypatch):
      assert run["calls"] == [], run["name"]
      assert "business event record failed" in run["outcome"]["error"], run["name"]
    recorder = RecordedEngine({})
    recorder.install(monkeypatch)
    with pytest.raises(BookkeepingDatabaseError):
      await create_salary_run_entries(session, COMPANY, USER, two_vouchers(0))
    assert recorder.calls == []

  async def test_records_what_happened_in_business_terms_one_event_per_run_and_nothing_per_employee(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    await run_scenarios(session, monkeypatch)
    first = await run_event(session, 0)
    expected: dict[str, Any] = {
      "kind": "payroll.salary_paid",
      "category": "expense.personnel",
      "subject_type": "salary_run",
      "subject": run_id_of(0),
      # One employee: the run's counterparty.
      "party_type": "employee",
      "party": EMPLOYEE_A,
      "currency": "SEK",
      "amount": 30000,
      "amount_sek": 30000,
      "tax_amounts": [],
      "evidence": {"link_basis": "user_created"},
      "pending_operation_id": None,
      "jurisdiction": "SE",
      "idempotency_key": f"payroll.salary_paid:salary_run:{run_id_of(0)}",
    }
    assert {k: first[k] for k in expected} == expected
    assert first["occurred_on"].isoformat() == "2026-06-25"
    assert first["mapping_version"].startswith("se.salary-run@")
    # Two employees: no single party; the amount is the run's bruttolön.
    second = await run_event(session, 1)
    assert (second["party_type"], second["party"], second["amount"], second["amount_sek"]) == (None, None, 76000, 76000)
    for index in range(len(SCENARIOS)):
      evidence = json.dumps((await run_event(session, index))["evidence"])
      assert EMPLOYEE_A not in evidence
      assert EMPLOYEE_B not in evidence

  async def test_a_resumed_booking_links_the_vouchers_it_posts_to_the_event_the_interrupted_attempt_recorded(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    await seed_company(session)
    recorder = RecordedEngine({})
    recorder.install(monkeypatch)
    input_ = {
      "fiscal_period_id": PERIOD,
      "entry_date": "2026-06-25",
      "description": "x",
      "source_type": "salary_payment",
      "lines": [
        {"account_number": "7510", "debit_amount": 1, "credit_amount": 0},
        {"account_number": "2731", "debit_amount": 0, "credit_amount": 1},
      ],
    }
    connection = (await session.connection()).sync_connection
    for _ in range(2):
      event = salary_run_business_event(SCENARIOS[3]["run"], {"link_basis": "user_created", "link_evidence": None})
      with event_inserts(connection) as inserts:
        await posting_port.post_journal_entry_set(session, COMPANY, USER, event=event, inputs=[input_])
      assert len(inserts) == 1
    links = [call[6]["businessEvent"]["id"] for call in recorder.calls if call[0] == "createDraftEntry"]
    assert links == [(await run_event(session, 3))["event_id"]] * 2
