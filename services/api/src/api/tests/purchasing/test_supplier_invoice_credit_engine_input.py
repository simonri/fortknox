"""Port of src/lib/supplier-invoices/__tests__/credit.engine-input.test.ts (5 cases).

Posting port, step 2d: what the credit of a supplier invoice (credit_supplier_invoice) hands the engine, recorded call by
call and compared with Accounted's committed fixture (fixtures/supplier_invoice_credit.engine-input.json, copied
verbatim), taken before the producer went through the port. When the credit note cannot point at its verifikat, or a
concurrent credit won the race, the door takes the verifikat back with reverse_entry on the credit date.

The company, the supplier, the booked original and its rows are real and only the engine is replaced: its
create_journal_entry answers a posted verifikat of the company, recorded as the TS's je-credit-<index>, and the credit
note's own id is recorded as the TS's fixed one. A refused link is a trigger that refuses the pointer's update, a refused
event one that refuses the business_events insert, and the race is lost to an update made while the verifikat posts. Each
scenario runs in a savepoint of its own.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import accruals_service, engine
from api.bookkeeping.accruals_service import CancelSchedulesResult
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.settings import settings
from api.supplier_invoices.credit import credit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, left_out, record_engine_call
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

log = structlog.get_logger("test")
FIXTURE = Path(__file__).parent / "fixtures" / "supplier_invoice_credit.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"

# What the door meets after the credit verifikat is posted, by scenario name.
SCENARIOS: list[tuple[str, str]] = [
  ("a credit on the credit note's date: the reversing verifikat is posted", "linked"),
  ("the credit note cannot point at its verifikat: the verifikat is reversed on the credit date", "link_refused"),
  ("a concurrent credit won the race: the losing verifikat is reversed on the credit date", "race_lost"),
]


def invoice_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def credit_note_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000c{index + 1:04d}"


async def insert_original(session: AsyncSession, company: UUID, user: User, index: int) -> None:
  """An approved, booked invoice of 1 200 + 300 moms from Kontorsbolaget AB with its two rows."""
  await insert_supplier(session, company, user.id, supplier_id=SUPPLIER, name="Kontorsbolaget AB")
  await insert_si(
    session,
    company,
    user.id,
    id=invoice_id(index),
    supplier_id=SUPPLIER,
    supplier_invoice_number=f"F-{3000 + index}",
    invoice_date=date(2026, 9, 1),
    due_date=date(2026, 10, 1),
    status="approved",
    subtotal=1200,
    subtotal_sek=1200,
    vat_amount=300,
    vat_amount_sek=300,
    total=1500,
    total_sek=1500,
    remaining_amount=1500,
    registration_journal_entry_id=await posted_entry(session, company, user),
    arrival_number=50 + index,
  )
  for sort_order, (description, amount, account) in enumerate([("Skärmar", 1000, "5410"), ("Pärmar", 200, "6110")]):
    await put(
      session,
      "supplier_invoice_items",
      {
        "supplier_invoice_id": invoice_id(index),
        "sort_order": sort_order,
        "description": description,
        "quantity": 1,
        "unit": "st",
        "unit_price": amount,
        "line_total": amount,
        "account_number": account,
        "vat_rate": 0.25,
        "vat_amount": amount / 4,
      },
    )


async def run_scenario(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, index: int, name: str, after: str) -> dict[str, Any]:
  await set_settings(session, company, accounting_method="accrual", bookkeeping_locked_through=None, next_arrival_number=60 + index)
  await insert_original(session, company, user, index)
  ids = {str(company): COMPANY, str(user.id): USER}
  creates: list[list[Any]] = []
  reversals: list[list[Any]] = []

  async def find_fiscal_period(*_: Any) -> str:
    return PERIOD

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    creates.append([*left_out(args), *([kwargs] if kwargs else [])])
    ids[str(args[3]["source_id"])] = credit_note_id(index)
    entry_id = str(await posted_entry(session, company, user))
    ids[entry_id] = f"je-credit-{index}"
    if after == "link_refused":
      await refuse_writes(session, "supplier_invoices", column="registration_journal_entry_id")
    if after == "race_lost":
      await session.execute(text("UPDATE supplier_invoices SET status = 'credited' WHERE id = CAST(:id AS uuid)"), {"id": invoice_id(index)})
    return {**args[3], "id": entry_id}

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    reversals.append([*args, *([kwargs] if kwargs else [])])
    return {"id": f"storno-{args[3]}", "status": "posted"}

  async def cancel_schedules(*_args: Any, **_kwargs: Any) -> CancelSchedulesResult:
    return CancelSchedulesResult(cancelled_schedules=0, reversed_entries=0, failed_reversals=0)

  async def emit(_event: Any) -> None:
    return None

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  monkeypatch.setattr(accruals_service, "cancel_schedules_for_source", cancel_schedules)

  result = await credit_supplier_invoice(
    OperationContext(session=session, company_id=company, user_id=user.id, log=log),
    invoice_id(index),
    {"credit_date": "2026-09-20", "supplier_credit_note_number": f"KF-{3000 + index}"},
    emit=emit,
  )
  outcome = {"ok": True, "journal_entry_id": result.data["journal_entry_id"]} if result.ok else {"ok": False, "code": result.code, "details": result.details}

  def renamed(value: Any) -> Any:
    """`value` through JSON, with the run's own ids as the fixture's."""
    if isinstance(value, dict):
      return {k: renamed(v) for k, v in value.items()}
    if isinstance(value, list):
      return [renamed(v) for v in value]
    return ids.get(str(value), value) if isinstance(value, str | UUID) else value

  create_calls = [as_recorded(renamed(record_engine_call(c))) for c in creates]
  reverse_calls = [as_recorded(renamed(record_engine_call(c))) for c in reversals]
  linked = [link["id"] for call in [*create_calls, *reverse_calls] for link in event_links_of(call)]
  stored = (await session.execute(text("SELECT count(*) FROM business_events WHERE company_id = :c"), {"c": company})).scalar_one()
  assert stored == len(linked), name
  return {
    "name": name,
    "createCalls": create_calls,
    "reverseCalls": reverse_calls,
    "outcome": renamed(outcome),
    "events": renamed(await events_of(session, linked)),
  }


async def run_scenarios(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, (name, after) in enumerate(SCENARIOS):
    savepoint = await session.begin_nested()
    out.append(await run_scenario(session, company, user, monkeypatch, index, name, after))
    await savepoint.rollback()
  return out


def shape(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: r[k] for k in ("name", "createCalls", "reverseCalls", "outcome")} for r in runs]


class TestSupplierInvoiceCreditEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, company, user, monkeypatch)
    recorded = [
      {
        "name": r["name"],
        "createJournalEntry": [trim_trailing_undefined(c) for c in r["createCalls"]],
        "reverseEntry": r["reverseCalls"],
        "outcome": r["outcome"],
      }
      for r in runs
    ]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in runs for event in r["events"]] == []
    assert [len(r["createCalls"]) for r in runs] == [1, 1, 1]

  async def test_with_posting_events_shadow_hands_the_engine_the_same_calls_plus_only_the_event_links(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, company, user, monkeypatch)
    for run, before in zip(shadow, off, strict=True):
      name = run["name"]
      assert run["outcome"] == before["outcome"], name
      # One event per posting: the credit, and the storno when the door made one.
      assert len(run["events"]) == len(before["createCalls"]) + len(before["reverseCalls"]), name
      [create] = run["createCalls"]
      assert create[0] == 7, name
      assert create[1:5] == before["createCalls"][0][1:5], name
      assert create[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], name
      assert create[7] == {"businessEvent": {"id": run["events"][0]["id"], "role": "produced", "onFailure": "log"}}, name
      assert len(run["reverseCalls"]) == len(before["reverseCalls"]), name
      for call, before_call in zip(run["reverseCalls"], before["reverseCalls"], strict=True):
        assert before_call[0] == 5, name
        assert call[0] == 6, name
        assert call[1:6] == before_call[1:6], name
        assert call[6] == {"businessEvent": {"id": run["events"][1]["id"], "role": "reversal", "onFailure": "log"}}, name

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_calls(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert shape(await run_scenarios(session, company, user, monkeypatch)) == shape(off)

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_credit_before_the_engine_is_called(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, company, user, monkeypatch):
      assert (run["createCalls"], run["reverseCalls"]) == ([], []), run["name"]
      assert (run["outcome"]["ok"], run["outcome"]["code"]) == (False, "SI_CREDIT_FAILED"), run["name"]

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, company, user, monkeypatch)
    for index, run in enumerate(runs):
      credited = run["events"][0]
      matches(
        credited,
        {
          "kind": "purchase.credited",
          "category": None,
          "occurred_on": "2026-09-20",
          "subject_type": "supplier_invoice",
          "subject_id": credit_note_id(index),
          "party_type": "supplier",
          "party_id": SUPPLIER,
          "currency": "SEK",
          "amount": 1500,
          "amount_sek": 1500,
          "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
          "evidence": {"link_basis": "user_created"},
          "jurisdiction": "SE",
        },
      )
      assert credited["mapping_version"].startswith("se.supplier-invoice-lines@"), run["name"]
    # The storno the door makes of its own verifikat: no one chose it.
    for run in runs[1:]:
      matches(
        run["events"][1],
        {
          "kind": "ledger.storno",
          "subject_type": "supplier_invoice",
          "subject_id": run["events"][0]["subject_id"],
          "party_type": None,
          "amount": None,
          "evidence": {"link_basis": "system_derived"},
          "mapping_version": None,
        },
      )
