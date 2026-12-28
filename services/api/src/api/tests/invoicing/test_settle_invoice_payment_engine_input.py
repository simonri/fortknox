"""Port of src/lib/invoices/__tests__/settle-invoice-payment.engine-input.test.ts (5 cases).

Posting port, step 2f-2: what settle_invoice_payment (the write path of every mark-paid door and the kontantfaktura at
issue) hands the engine, recorded call by call and compared with Accounted's committed fixture
(fixtures/settle_invoice_payment.engine-input.json, copied verbatim), taken before the payments went through the port. Its
three shapes: the person's own rows, the generated kontantmetoden entry and the generated 1510 clearing. The generators run
for real; only the engine's create_journal_entry and find_fiscal_period are recorded, and the settlement's side effects
after the posting (suggestions, invoice.paid) are left out, as in the TS.

The invoices, the payment rows and the status update are real rows, so the fake engine answers with a real verifikat; each
run is rolled back, so the next one settles the same invoices again.
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.invoices import settle_invoice_payment as settle_module
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import (
  COMPANY,
  CUSTOMER,
  PERIOD,
  USER,
  UUID_RE,
  as_recorded,
  event_ids,
  events_of,
  invoice_id,
  matches,
  trim_trailing_undefined,
)
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import invoice as invoice_literal
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "settle_invoice_payment.engine-input.json"

# Which of the invoice literal's columns the stored row takes too.
STORED = ("currency", "exchange_rate", "subtotal", "subtotal_sek", "vat_amount", "vat_amount_sek", "total", "total_sek", "vat_treatment", "remaining_amount")


@dataclass
class Scenario:
  name: str
  invoice: dict[str, Any]
  params: dict[str, Any]
  # A None journal_entry_id: never booked.
  booked: bool = True
  no_period: bool = False


def invoice(index: int, **overrides: Any) -> dict[str, Any]:
  return invoice_literal(index, **{"customer": {"name": "Kund AB"}, **overrides})


def params(payment_date: str, method: str = "accrual", amount: Any = 1500, account: str = "1930", source: str = "manual", **extra: Any) -> dict[str, Any]:
  return {
    "payment_date": payment_date,
    "accounting_method": method,
    "payment_amount_in_invoice_currency": amount,
    "settlement_account_number": account,
    "payment_source": source,
    **extra,
  }


def row(account: str, debit: Any, credit: Any, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


EUR = {
  "currency": "EUR",
  "exchange_rate": 11.5,
  "subtotal": 200,
  "subtotal_sek": 2300,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 200,
  "total_sek": 2300,
  "remaining_amount": 200,
  "vat_treatment": "reverse_charge",
}

SCENARIOS = [
  Scenario("clearing: an issued invoice paid in full (mark-paid without lines)", invoice(0), params("2026-09-15")),
  Scenario(
    "clearing: an EUR invoice with a kursvinst, to the account the invoice asked for",
    invoice(1, **EUR),
    params("2026-09-16", amount=200, account="1931", exchange_rate_difference=40),
  ),
  Scenario("clearing: a Stripe payment into the PSP balance on 1686", invoice(2), params("2026-09-17", account="1686", source="stripe", external_ref="pi_123")),
  Scenario("cash: kontantmetoden books a never-booked invoice with its moms", invoice(3), params("2026-09-18", "cash"), booked=False),
  Scenario("cash: a kontantfaktura paid at issue under faktureringsmetoden", invoice(4), params("2026-09-01", recognize_sale_at_payment=True), booked=False),
  Scenario(
    "own rows: a partial payment on the person's rows",
    invoice(5),
    params("2026-09-19", amount=600, custom_lines=[row("1930", 600, 0, line_description="Delbetalning"), row("1510", 0, 600)]),
  ),
  Scenario(
    "own rows: kontantmetoden on the person's rows books as a cash payment",
    invoice(6, customer=None),
    params("2026-09-20", "cash", custom_lines=[row("1930", 1500, 0), row("3001", 0, 1200), row("2611", 0, 300)]),
    booked=False,
  ),
  Scenario(
    "own rows: no open fiscal period, refused before the engine",
    invoice(7),
    params("2026-09-21", custom_lines=[row("1930", 1500, 0), row("1510", 0, 1500)]),
    no_period=True,
  ),
  Scenario("clearing: no open fiscal period, refused", invoice(8), params("2026-09-22"), no_period=True),
]


async def seed(session: AsyncSession) -> UUID:
  """The company's books: every scenario's invoice, with its issue verifikat unless it was never booked."""
  await seed_recorded_company(session, COMPANY, USER)
  company, user = UUID(COMPANY), UUID(USER)
  period = await insert_period(session, company, user)
  await insert_customer(session, company, user, "Kund AB", id=UUID(CUSTOMER))
  for scenario in SCENARIOS:
    values = scenario.invoice
    registration: UUID | None = None
    if scenario.booked:
      lines = [("1510", values["total_sek"], 0), ("3001", 0, values["total_sek"])]
      registration, _ = await insert_entry(session, company, user, period, lines, entry_date=date(2026, 9, 1), source_type="invoice_created")
    values["journal_entry_id"] = str(registration) if registration else None
    await insert_invoice(
      session,
      company,
      user,
      status="sent",
      invoice_number=values["invoice_number"],
      customer_id=UUID(CUSTOMER),
      invoice_date=date(2026, 9, 1),
      due_date=date(2026, 9, 30),
      id=UUID(values["id"]),
      paid_amount=0,
      journal_entry_id=registration,
      **{column: values[column] for column in STORED},
    )
  return period


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, period: UUID, *, refuse_event: bool = False) -> list[dict[str, Any]]:
  async def nothing(*_: Any, **__: Any) -> None:
    return None

  monkeypatch.setattr(settle_module, "clear_settled_invoice_suggestions", nothing)
  monkeypatch.setattr(settle_module, "emit_invoice_paid_if_settled", nothing)
  run = await session.begin_nested()
  if refuse_event:
    await refuse_writes(session, "business_events")
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    calls: list[list[Any]] = []
    # The TS's je-N, by the verifikat the fake engine answered with.
    names: dict[str | None, str] = {}

    async def find_fiscal_period(*_: Any, _no_period: bool = scenario.no_period) -> str | None:
      return None if _no_period else PERIOD

    async def create_journal_entry(
      *args: Any, _calls: list[list[Any]] = calls, _names: dict[str | None, str] = names, _index: int = index, **kwargs: Any
    ) -> Any:
      _calls.append([*left_out(args), *([kwargs] if kwargs else [])])
      entry, _ = await insert_entry(session, UUID(COMPANY), UUID(USER), period, [("1930", 1, 0), ("1510", 0, 1)], entry_date=date(2026, 9, 15))
      _names[str(entry)] = f"je-{_index}"
      return {**args[3], "id": str(entry)}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    result = await settle_invoice_payment(session, COMPANY, USER, invoice=scenario.invoice, entity_type="aktiebolag", **scenario.params)
    written = await session.execute(
      text("""
        SELECT (SELECT count(*) FROM invoice_payments p WHERE p.invoice_id = i.id) AS payment_rows, i.status <> 'sent' AS updated
        FROM invoices i WHERE i.id = CAST(:i AS uuid)
      """),
      {"i": scenario.invoice["id"]},
    )
    payment_rows, updated = written.one()
    recorded = {"name": scenario.name, "calls": [as_recorded(record_engine_call(c)) for c in calls]}
    out.append(
      {
        **recorded,
        "outcome": {"ok": True, "status": result["newStatus"], "journalEntryId": names.get(result["journalEntryId"])}
        if result["ok"]
        else {"ok": False, "code": result["code"]},
        "events": await events_of(session, event_ids(recorded)),
        "writes": {"paymentRows": payment_rows, "invoiceUpdates": int(updated)},
      }
    )
  await run.rollback()
  return out


class TestSettleInvoicePaymentEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    with event_inserts((await session.connection()).sync_connection) as inserts:
      runs = await run_scenarios(session, monkeypatch, period)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "outcome": r["outcome"]} for r in runs]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert inserts == []

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch, period)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, monkeypatch, period)
    for run, before in zip(shadow, off, strict=True):
      name = run["name"]
      assert run["outcome"] == before["outcome"], name
      assert run["writes"] == before["writes"], name
      assert len(run["calls"]) == len(before["calls"]), name
      assert len(run["events"]) == len(before["calls"]), name
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        assert trim_trailing_undefined(before_call)[0] == 4, name
        assert call[0] == 7, name
        assert call[1:5] == before_call[1:5], name
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], name
        assert event_links_of(call) == [{"id": run["events"][0]["id"], "role": "produced", "onFailure": "log"}], name

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch, period)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert await run_scenarios(session, monkeypatch, period, refuse_event=True) == off

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_payment_before_the_engine_with_nothing_written(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch, period)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    refused = await run_scenarios(session, monkeypatch, period, refuse_event=True)
    for run, before in zip(refused, off, strict=True):
      assert run["calls"] == [], run["name"]
      if not before["calls"]:
        assert run["outcome"] == before["outcome"], run["name"]
      else:
        assert run["outcome"] == {"ok": False, "code": "BOOKKEEPING_ERROR"}, run["name"]
        assert run["writes"] == {"paymentRows": 0, "invoiceUpdates": 0}, run["name"]

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, monkeypatch, period)

    def event(prefix: str) -> dict[str, Any]:
      return next(r for r in runs if r["name"].startswith(prefix))["events"][0]

    paid = event("clearing: an issued invoice paid in full")
    matches(
      paid,
      {
        "kind": "sale.payment_received",
        "category": None,
        "occurred_on": "2026-09-15",
        "subject_type": "invoice",
        "subject_id": invoice_id(0),
        "party_type": "customer",
        "party_id": CUSTOMER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [],
        # The payment row's basis: the person said the invoice is paid.
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.customer-payment-lines@", paid["mapping_version"])
    matches(event("clearing: an EUR invoice"), {"currency": "EUR", "amount": 200, "amount_sek": 2340, "tax_amounts": []})
    # A payment sync: nobody chose the pair; its reference rides along.
    matches(
      event("clearing: a Stripe payment"),
      {"amount_sek": 1500, "evidence": {"link_basis": "system_derived", "link_evidence": {"source_system": "stripe", "reference": "pi_123"}}},
    )
    # The sale is booked at payment: its moms rides along.
    for name in ("cash: kontantmetoden books", "cash: a kontantfaktura"):
      matches(event(name), {"amount": 1500, "amount_sek": 1500, "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}]})
      assert re.match(r"^se\.customer-payment-lines@", event(name)["mapping_version"])
    # The person's own rows: the debt settled, but no rule and no payment account.
    matches(event("own rows: a partial payment"), {"amount": 600, "amount_sek": None, "mapping_version": None, "tax_amounts": []})
    matches(event("own rows: kontantmetoden"), {"amount": 1500, "amount_sek": None, "mapping_version": None, "tax_amounts": [{"amount_sek": 300}]})
    for run in runs:
      for recorded in run["events"]:
        assert UUID_RE.match(recorded["id"]), run["name"]
