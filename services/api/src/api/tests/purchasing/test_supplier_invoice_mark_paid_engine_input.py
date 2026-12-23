"""Port of src/app/api/supplier-invoices/[id]/mark-paid/__tests__/route.engine-input.test.ts (5 cases).

Posting port, step 2e: what the dashboard mark-paid door hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/mark_paid_route.engine-input.json, copied verbatim), taken before the door went
through the port. The payment verifikat comes from the person's own rows, the kontantmetoden generator or the 2440
clearing generator; a payment that loses the settlement race, or whose payment row cannot be recorded, is cancelled
through the engine's cleanup door.

The invoices are real rows and only the engine is replaced: its create_journal_entry answers a posted verifikat of the
company (the payment row's foreign key), recorded as the TS's je-<index>. The race is a payment another request commits
while the verifikat is posted, the failed payment row a trigger that refuses the insert. Each scenario runs in a
savepoint of its own, so a second run starts from the same rows.

The other four run the scenarios with POSTING_EVENTS shadow and strict. The door posts through the posting port in
bookSupplierSettlement, invoicing's module, so they wait for that stub.
"""

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine
from api.events.bus import event_bus
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, left_out, record_engine_call
from api.tests.purchasing.mark_paid_fakes import registration_voucher
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "mark_paid_route.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"

SETTLEMENT_STUB = "api.invoices.settle_supplier_payment.book_supplier_settlement"


def invoice_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


DOMESTIC_ITEMS: list[dict[str, Any]] = [
  {"sort_order": 0, "description": "Skärmar", "unit_price": 1000, "line_total": 1000, "account_number": "5410", "vat_amount": 250},
  {"sort_order": 1, "description": "Pärmar", "unit_price": 200, "line_total": 200, "account_number": "6110", "vat_amount": 50},
]

OWN_ROWS = [
  {"account_number": "2440", "debit_amount": 1500, "credit_amount": 0, "line_description": "Egen rad"},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 1500},
]

# `booked`: the invoice carries its registration verifikat; `lose_race`: a concurrent payment settles the invoice
# before this one does; `payment_row_fails`: the supplier_invoice_payments row cannot be written.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "accrual: a registered SEK invoice paid in full from the default account",
    "body": {"payment_date": "2026-09-28"},
    "method": "accrual",
    "booked": True,
  },
  {
    "name": "accrual: a partial payment from a named account with a note",
    "invoice": {"default_dimensions": {"6": "P100"}},
    "body": {"payment_date": "2026-09-29", "amount": 600, "payment_account": "1931", "notes": "Delbetalning"},
    "method": "accrual",
    "booked": True,
  },
  {
    "name": "cash: a never-booked invoice under kontantmetoden",
    "body": {"payment_date": "2026-09-30"},
    "method": "cash",
    "booked": False,
  },
  {
    "name": "custom lines: the person's own rows on a registered invoice",
    "body": {"payment_date": "2026-10-01", "lines": OWN_ROWS},
    "method": "accrual",
    "booked": True,
  },
  {
    "name": "custom lines: the person's own kontantmetoden rows",
    "body": {
      "payment_date": "2026-10-02",
      "lines": [
        {"account_number": "5410", "debit_amount": 1200, "credit_amount": 0},
        {"account_number": "2641", "debit_amount": 300, "credit_amount": 0},
        {"account_number": "2893", "debit_amount": 0, "credit_amount": 1500},
      ],
    },
    "method": "cash",
    "booked": False,
  },
  {
    "name": "a concurrent payment wins: the payment verifikat is cancelled",
    "body": {"payment_date": "2026-10-03"},
    "method": "accrual",
    "booked": True,
    "lose_race": True,
  },
  {
    "name": "the payment row cannot be recorded: the verifikat is cancelled, the invoice never moved",
    "body": {"payment_date": "2026-10-04"},
    "method": "accrual",
    "booked": True,
    "payment_row_fails": True,
  },
]


async def seed(session: AsyncSession, company: UUID, user: User, index: int, scenario: dict[str, Any]) -> None:
  await set_settings(session, company, accounting_method=scenario["method"])
  await insert_supplier(session, company, user.id, supplier_id=SUPPLIER, name="Kontorsbolaget AB")
  await insert_si(
    session,
    company,
    user.id,
    supplier_id=SUPPLIER,
    **{
      "id": invoice_id(index),
      "arrival_number": 100 + index,
      "supplier_invoice_number": f"F-{5000 + index}",
      "invoice_date": dt.date(2026, 9, 1),
      "due_date": dt.date(2026, 9, 30),
      "subtotal": 1200,
      "vat_amount": 300,
      "vat_amount_sek": 300,
      "total": 1500,
      "total_sek": 1500,
      "vat_treatment": "standard_25",
      "remaining_amount": 1500,
      "registration_journal_entry_id": await registration_voucher(session, company, user, 1500) if scenario["booked"] else None,
      **scenario.get("invoice", {}),
    },
  )
  for item in DOMESTIC_ITEMS:
    await put(session, "supplier_invoice_items", {"supplier_invoice_id": invoice_id(index), "quantity": 1, "vat_rate": 0.25, **item})
  if scenario.get("payment_row_fails"):
    await refuse_writes(session, "supplier_invoice_payments")


async def run_scenario(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, index: int, scenario: dict[str, Any]
) -> dict[str, Any]:
  await seed(session, company, user, index, scenario)
  ids = {str(company): COMPANY, str(user.id): USER}
  calls: list[list[Any]] = []
  cancels: list[list[Any]] = []

  async def find_fiscal_period(*_: Any) -> str:
    return PERIOD

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append([args[0], ids[str(args[1])], ids[str(args[2])], args[3], *left_out(args)[4:], *([kwargs] if kwargs else [])])
    entry_id = str(await posted_entry(session, company, user))
    ids[entry_id] = f"je-{index}"
    if scenario.get("lose_race"):
      await session.execute(
        text("UPDATE supplier_invoices SET status = 'paid', paid_amount = total, remaining_amount = 0 WHERE id = :id"), {"id": invoice_id(index)}
      )
    return {**args[3], "id": entry_id}

  async def cancel_orphaned_entry(*args: Any, gap_explanation: str | None = None) -> None:
    cancels.append([args[0], *(ids[str(a)] for a in args[1:]), {"gapExplanation": gap_explanation}])

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "cancel_orphaned_entry", cancel_orphaned_entry)

  response = await client.post(f"/supplier-invoices/{invoice_id(index)}/mark-paid", json=scenario["body"])
  body = response.json()
  recorded = [as_recorded(record_engine_call(c)) for c in calls]
  event_ids = (await session.execute(text("SELECT id::text FROM business_events WHERE company_id = :c"), {"c": company})).scalars().all()
  return {
    "name": scenario["name"],
    "calls": recorded,
    "cancels": [as_recorded(record_engine_call(c)) for c in cancels],
    "outcome": {
      "status": response.status_code,
      "journal_entry_id": ids.get(body.get("journal_entry_id")),
      "error": (body.get("error") or {}).get("code"),
    },
    "events": await events_of(session, list(event_ids)),
  }


async def run_scenarios(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
  async def emit(*_args: Any, **_kwargs: Any) -> None:
    return None

  monkeypatch.setattr(event_bus, "emit", emit)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    savepoint = await session.begin_nested()
    out.append(await run_scenario(client, session, company, user, monkeypatch, index, scenario))
    await savepoint.rollback()
  return out


class TestDashboardSupplierMarkPaidEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(client, session, company, user, monkeypatch)
    recorded = [
      {"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "cancels": r["cancels"], "outcome": r["outcome"]} for r in runs
    ]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in runs for event in r["events"]] == []

  @pytest.mark.needs_stub(SETTLEMENT_STUB)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(client, session, company, user, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(client, session, company, user, monkeypatch)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert run["cancels"] == before["cancels"], run["name"]
      assert len(run["calls"]) == len(before["calls"]), run["name"]
      assert len(run["events"]) == len(before["calls"]), run["name"]
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        assert trim_trailing_undefined(before_call)[0] == 4, run["name"]
        assert call[0] == 7, run["name"]
        assert call[1:5] == before_call[1:5], run["name"]
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
        assert event_links_of(call) == [{"id": run["events"][0]["id"], "role": "produced", "onFailure": "log"}], run["name"]

  @pytest.mark.needs_stub(SETTLEMENT_STUB)
  async def test_with_posting_events_shadow_a_refused_event_write_still_books_with_exactly_the_off_call(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(client, session, company, user, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert await run_scenarios(client, session, company, user, monkeypatch) == off

  @pytest.mark.needs_stub(SETTLEMENT_STUB)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_payment_before_the_engine_is_called(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(client, session, company, user, monkeypatch):
      assert run["calls"] == [], run["name"]
      assert run["cancels"] == [], run["name"]
      assert run["outcome"]["status"] >= 400, run["name"]

  @pytest.mark.needs_stub(SETTLEMENT_STUB)
  async def test_records_what_happened_in_business_terms(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(client, session, company, user, monkeypatch)

    def event(prefix: str) -> dict[str, Any]:
      return next(r["events"][0] for r in runs if r["name"].startswith(prefix))

    in_full = event("accrual: a registered SEK invoice paid in full")
    matches(
      in_full,
      {
        "kind": "purchase.paid",
        "category": None,
        "occurred_on": "2026-09-28",
        "subject_type": "supplier_invoice",
        "subject_id": invoice_id(0),
        "party_type": "supplier",
        "party_id": SUPPLIER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.supplier-payment-lines@", in_full["mapping_version"])
    matches(event("accrual: a partial payment from a named account"), {"amount": 600, "amount_sek": 600})
    stated_vat = [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}]
    matches(event("cash: a never-booked invoice"), {"amount": 1500, "amount_sek": 1500, "tax_amounts": stated_vat})
    # The person's own rows and no payment account named: no SEK and no rule source.
    matches(event("custom lines: the person's own rows"), {"amount": 1500, "amount_sek": None, "mapping_version": None})
    matches(
      event("custom lines: the person's own kontantmetoden rows"),
      {"amount_sek": None, "mapping_version": None, "tax_amounts": stated_vat},
    )
