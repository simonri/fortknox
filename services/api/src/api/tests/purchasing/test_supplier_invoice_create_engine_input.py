"""Port of src/lib/supplier-invoices/__tests__/create.engine-input.test.ts (5 cases).

Posting port, step 2d: what the registration of a supplier invoice (create_supplier_invoice under faktureringsmetoden)
hands the engine, recorded call by call and compared with Accounted's committed fixture
(fixtures/supplier_invoice_create.engine-input.json, copied verbatim), taken before the producer went through the port.
When the invoice cannot point at its verifikat, or the engine threw after the verifikat may have posted, the door asks
the books and takes a posted registration back with reverse_entry on the invoice date.

The company, the supplier and the invoice are real rows and only the engine is replaced: its create_journal_entry
answers a posted verifikat of the company (the invoice's foreign key), recorded as the TS's je-reg-<index>, and the
invoice's own id is recorded as the TS's fixed one. A refused link is a trigger that refuses the pointer's update, a
refused event one that refuses the business_events insert. Each scenario runs in a savepoint of its own.
"""

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import engine
from api.events.bus import event_bus
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import create as create_service
from api.tests.banking.categorize_fakes import posted_entry, replica
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, left_out, record_engine_call
from api.tests.purchasing.si_fakes import stub_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

log = structlog.get_logger("test")
FIXTURE = Path(__file__).parent / "fixtures" / "supplier_invoice_create.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
POSTED_ELSEWHERE = "00000000-0000-4000-8000-0000000e9999"


def invoice_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


# `after`: what happens once the generator is called.
SCENARIOS: list[dict[str, Any]] = [
  {"name": "a domestic invoice at 25 %: the registration verifikat is posted", "body": {}, "after": "linked"},
  {
    "name": "an invoice in EUR under reverse charge with invoice dimensions",
    "body": {
      "currency": "EUR",
      "exchange_rate": 11.5,
      "reverse_charge": True,
      "default_dimensions": {"6": "P100"},
      "items": [{"description": "Hosting", "amount": 150, "account_number": "6540", "vat_rate": 0, "reverse_charge_rate": 0.25}],
    },
    "after": "linked",
  },
  {
    "name": "the invoice cannot point at its verifikat: the registration is reversed on the invoice date",
    "body": {},
    "after": "link_refused",
  },
  {
    "name": "the engine threw after the verifikat posted: the posted registration is found and reversed",
    "body": {},
    "after": "engine_threw_after_posting",
  },
]


def request_body(index: int, overrides: dict[str, Any]) -> dict[str, Any]:
  return {
    "supplier_id": SUPPLIER,
    "supplier_invoice_number": f"F-{4000 + index}",
    "invoice_date": "2026-09-01",
    "due_date": "2026-09-30",
    "items": [
      {"description": "Skärmar", "amount": 1000, "account_number": "5410", "vat_rate": 0.25},
      {"description": "Pärmar", "amount": 200, "account_number": "6110", "vat_rate": 0.25},
    ],
    **overrides,
  }


async def run_scenario(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, index: int, scenario: dict[str, Any]
) -> dict[str, Any]:
  supplier_type = "eu_business" if scenario["body"].get("reverse_charge") else "swedish_business"
  await stub_registration(
    session, company, user, supplier={"supplier_id": SUPPLIER, "name": "Leverantören AB", "supplier_type": supplier_type}, arrival=70 + index
  )
  ids = {str(company): COMPANY, str(user.id): USER}
  creates: list[list[Any]] = []
  reversals: list[list[Any]] = []

  async def find_fiscal_period(*_: Any) -> str:
    return PERIOD

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    creates.append([*left_out(args), *([kwargs] if kwargs else [])])
    source_id = str(args[3]["source_id"])
    ids[source_id] = invoice_id(index)
    entry_id = str(await posted_entry(session, company, user))
    if scenario["after"] == "engine_threw_after_posting":
      ids[entry_id] = POSTED_ELSEWHERE
      async with replica(session):
        await session.execute(
          text("UPDATE journal_entries SET source_type = 'supplier_invoice_registered', source_id = CAST(:s AS uuid) WHERE id = CAST(:id AS uuid)"),
          {"s": source_id, "id": entry_id},
        )
      raise RuntimeError("connection reset after commit")
    ids[entry_id] = f"je-reg-{index}"
    if scenario["after"] == "link_refused":
      await refuse_writes(session, "supplier_invoices", column="registration_journal_entry_id")
    return {**args[3], "id": entry_id}

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    reversals.append([*args, *([kwargs] if kwargs else [])])
    return {"id": f"storno-{args[3]}", "status": "posted"}

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)

  result = await create_service.create_supplier_invoice(session, company, user.id, log, request_body(index, scenario["body"]))
  outcome = (
    {"ok": True, "registrationJournalEntryId": result.registration_journal_entry_id}
    if result.ok
    else {"ok": False, "code": result.code, "details": result.details}
  )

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
  assert stored == len(linked), scenario["name"]
  return {
    "name": scenario["name"],
    "createCalls": create_calls,
    "reverseCalls": reverse_calls,
    "outcome": renamed(outcome),
    "events": renamed(await events_of(session, linked)),
    "invoiceUuid": next((k for k, v in ids.items() if v == invoice_id(index)), None),
    "status": (await session.execute(text("SELECT status FROM supplier_invoices WHERE company_id = :c"), {"c": company})).scalar_one_or_none(),
  }


async def run_scenarios(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  async def emit(*_args: Any, **_kwargs: Any) -> None:
    return None

  monkeypatch.setattr(event_bus, "emit", emit)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    savepoint = await session.begin_nested()
    out.append(await run_scenario(session, company, user, monkeypatch, index, scenario))
    await savepoint.rollback()
  return out


def shape(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: r[k] for k in ("name", "createCalls", "reverseCalls", "outcome", "status")} for r in runs]


class TestSupplierInvoiceRegistrationEngineInput:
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
    assert [len(r["createCalls"]) for r in runs] == [1, 1, 1, 1]
    assert [r["status"] for r in runs] == ["registered", "registered", "reversed", "reversed"]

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
      assert len(run["events"]) == len(before["createCalls"]) + len(before["reverseCalls"]), name
      [create] = run["createCalls"]
      assert create[0] == 7, name
      assert create[1:4] == before["createCalls"][0][1:4], name
      assert create[4] == before["createCalls"][0][4], name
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

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_registration_before_the_engine_is_called(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, company, user, monkeypatch):
      assert run["createCalls"] == [], run["name"]
      matches(run["outcome"], {"ok": False, "code": "SI_CREATE_FAILED"})
      # Nothing was booked: the invoice row is gone.
      assert run["status"] is None, run["name"]

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, company, user, monkeypatch)
    matches(
      runs[0]["events"][0],
      {
        "kind": "purchase.registered",
        "category": None,
        "occurred_on": "2026-09-01",
        "subject_type": "supplier_invoice",
        "subject_id": invoice_id(0),
        "party_type": "supplier",
        "party_id": SUPPLIER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"link_basis": "user_created"},
        "jurisdiction": "SE",
        "idempotency_key": f"purchase.registered:supplier_invoice:{runs[0]['invoiceUuid']}",
      },
    )
    matches(runs[1]["events"][0], {"currency": "EUR", "amount": 150, "amount_sek": 1725, "tax_amounts": []})
    # The undo storno: no one chose it.
    for run in runs[2:]:
      matches(
        run["events"][1],
        {
          "kind": "ledger.storno",
          "subject_type": "supplier_invoice",
          "subject_id": run["events"][0]["subject_id"],
          "party_type": None,
          "amount": None,
          "evidence": {"link_basis": "system_derived"},
        },
      )
