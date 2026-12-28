"""Port of src/lib/invoices/__tests__/book-supplier-bank-match.engine-input.test.ts (5 cases).

Posting port, step 2e: what book_supplier_bank_match (the dashboard match door and the debit of a signed bank payment order)
hands the engine, recorded call by call and compared with Accounted's committed fixture
(fixtures/book_supplier_bank_match.engine-input.json, copied verbatim), taken before the producer went through the port. The
payment verifikat comes either from the generator the plan names or from the person's own rows; a payment that loses the
settlement race is cancelled through the engine's cleanup door. The generators run for real; only the engine's
create_journal_entry, find_fiscal_period and cancel_orphaned_entry are recorded, and the side effects after the settlement
are left out, as in the TS.

The invoices, their registrations and the bank rows are real rows, so the fake engine answers with a real verifikat of the
lines it was given; each scenario is rolled back, so no scenario's payment looks like the next one's duplicate.
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import engine
from api.events.bus import event_bus
from api.invoices import book_supplier_bank_match as match_module
from api.invoices import service as invoices
from api.settings import settings
from api.tests.banking.conftest import insert_cash_account, insert_transaction
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import (
  COMPANY,
  PERIOD,
  USER,
  as_recorded,
  event_ids,
  events_of,
  matches,
  trim_trailing_undefined,
)
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "book_supplier_bank_match.engine-input.json"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
CASH_ACCOUNT = "00000000-0000-4000-8000-00000000ca01"
# The invoice literal's columns the stored row takes too.
STORED = ("arrival_number", "supplier_invoice_number", "currency", "exchange_rate", "subtotal", "vat_amount", "vat_amount_sek", "total", "total_sek")
STORED += ("vat_treatment", "reverse_charge", "remaining_amount")


def invoice_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def transaction_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000a{index + 1:04d}"


def item(sort_order: int, description: str, price: int, account: str, vat: int) -> dict[str, Any]:
  amounts = {"quantity": 1, "unit_price": price, "line_total": price, "account_number": account, "vat_rate": 0.25, "vat_amount": vat}
  return {"id": f"item-{sort_order}", "sort_order": sort_order, "description": description, **amounts, "dimensions": {}}


DOMESTIC_ITEMS = [item(0, "Skärmar", 1000, "5410", 250), item(1, "Pärmar", 200, "6110", 50)]


def invoice(index: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id(index),
    "company_id": COMPANY,
    "supplier_id": SUPPLIER,
    "arrival_number": 80 + index,
    "supplier_invoice_number": f"F-{4000 + index}",
    "invoice_date": "2026-09-01",
    "due_date": "2026-09-30",
    "status": "registered",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 1200,
    "vat_amount": 300,
    "vat_amount_sek": 300,
    "total": 1500,
    "total_sek": 1500,
    "vat_treatment": "standard_25",
    "reverse_charge": False,
    "paid_amount": 0,
    "remaining_amount": 1500,
    "document_id": None,
    "supplier": {"id": SUPPLIER, "name": "Kontorsbolaget AB", "supplier_type": "swedish_business"},
    "items": DOMESTIC_ITEMS,
    **overrides,
  }


@dataclass
class Scenario:
  name: str
  invoice: dict[str, Any]
  day: str
  amount: Any
  currency: str = "SEK"
  amount_sek: Any = None
  method: str = "accrual"
  custom_lines: list[dict[str, Any]] | None = None
  # Whether the invoice has its registration verifikat.
  registered: bool = True
  # A concurrent settlement wins the invoice's status compare-and-set.
  lose_race: bool = False
  action: str = "matched"
  link_basis: dict[str, Any] | None = None


def row(account: str, debit: Any, credit: Any, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


EUR = {
  "currency": "EUR",
  "exchange_rate": 11.5,
  "subtotal": 200,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 200,
  "total_sek": 2300,
  "remaining_amount": 200,
  "vat_treatment": "reverse_charge",
  "reverse_charge": True,
  "supplier": {"id": SUPPLIER, "name": "Hosting GmbH", "supplier_type": "eu_business"},
}

SCENARIOS = [
  Scenario("accrual: a SEK row pays a registered invoice in full", invoice(0), "2026-09-28", -1500),
  Scenario(
    "accrual: a whole-krona SEK row settles an öre invoice (3740)",
    invoice(1, total=1499.6, total_sek=1499.6, remaining_amount=1499.6),
    "2026-09-29",
    -1500,
  ),
  Scenario("accrual: a SEK row paying more than owed books the excess on 6570", invoice(2), "2026-09-30", -1525),
  Scenario("accrual: an EUR row clears at the booked rate with a kursdifferens", invoice(3, **EUR), "2026-10-01", -200, currency="EUR", amount_sek=-2311.4),
  Scenario("accrual: a partial SEK payment", invoice(4), "2026-10-02", -500),
  Scenario("cash: a never-booked domestic invoice settled from the row", invoice(5), "2026-10-03", -1500, method="cash", registered=False),
  Scenario(
    "custom lines: the person's own rows on a registered invoice",
    invoice(6),
    "2026-10-04",
    -1500,
    custom_lines=[row("2440", 1500, 0, line_description="Egen rad"), row("1930", 0, 1500)],
  ),
  Scenario(
    "custom lines: the person's own kontantmetoden rows",
    invoice(7),
    "2026-10-05",
    -1500,
    method="cash",
    custom_lines=[row("5410", 1200, 0), row("2641", 300, 0), row("1930", 0, 1500)],
    registered=False,
  ),
  Scenario(
    "custom lines that do not balance are refused before the engine",
    invoice(8),
    "2026-10-06",
    -1500,
    custom_lines=[row("2440", 1500, 0), row("1930", 0, 1400)],
  ),
  Scenario("a concurrent settlement wins: the payment verifikat is cancelled", invoice(9), "2026-10-07", -1500, lose_race=True),
  Scenario(
    "the debit of a signed bank payment order (auto_matched, rule basis)",
    invoice(10),
    "2026-10-08",
    -1500,
    action="auto_matched",
    link_basis={"basis": "rule_ocr_reference", "evidence": {"rule_id": "payment_order_debit", "reference": "PO-1"}},
  ),
]


async def _insert(session: AsyncSession, table: str, values: dict[str, Any]) -> None:
  await session.execute(text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)


async def seed(session: AsyncSession) -> UUID:
  """The company's books: every scenario's bank row and invoice, with its registration verifikat unless never booked."""
  await seed_recorded_company(session, COMPANY, USER)
  company, user = UUID(COMPANY), UUID(USER)
  owned = {"company_id": company, "user_id": user}
  period = await insert_period(session, company, user)
  await insert_cash_account(session, company, id=UUID(CASH_ACCOUNT))
  await _insert(session, "suppliers", {"id": UUID(SUPPLIER), **owned, "name": "Kontorsbolaget AB", "supplier_type": "swedish_business"})
  for index, scenario in enumerate(SCENARIOS):
    values = scenario.invoice
    registration: UUID | None = None
    if scenario.registered:
      lines = [("5410", values["total_sek"], 0), ("2440", 0, values["total_sek"])]
      registration, _ = await insert_entry(session, company, user, period, lines, entry_date=date(2026, 9, 1), source_type="supplier_invoice_registered")
    values["registration_journal_entry_id"] = str(registration) if registration else None
    await _insert(
      session,
      "supplier_invoices",
      {
        "id": UUID(values["id"]),
        **owned,
        "supplier_id": UUID(SUPPLIER),
        "invoice_date": date(2026, 9, 1),
        "due_date": date(2026, 9, 30),
        "status": "registered",
        "paid_amount": 0,
        "registration_journal_entry_id": registration,
        **{column: values[column] for column in STORED},
      },
    )
    await insert_transaction(
      session,
      company,
      user,
      id=UUID(transaction_id(index)),
      cash_account_id=UUID(CASH_ACCOUNT),
      amount=scenario.amount,
      amount_sek=scenario.amount_sek,
      currency=scenario.currency,
      tx_date=date.fromisoformat(scenario.day),
    )
  return period


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, period: UUID, *, refuse_event: bool = False) -> list[dict[str, Any]]:
  async def nothing(*_: Any, **__: Any) -> None:
    return None

  monkeypatch.setattr(match_module, "anchor_supplier_invoice_document", nothing)
  for name in ("log_match_event", "clear_settled_invoice_suggestions", "emit_supplier_invoice_paid_if_settled"):
    monkeypatch.setattr(invoices, name, nothing)
  monkeypatch.setattr(event_bus, "emit", nothing)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    run = await session.begin_nested()
    if refuse_event:
      await refuse_writes(session, "business_events")
    await session.execute(text("UPDATE cash_accounts SET currency = :cur WHERE id = :id"), {"cur": scenario.currency, "id": UUID(CASH_ACCOUNT)})
    await upsert_settings(session, UUID(COMPANY), UUID(USER), accounting_method=scenario.method)
    calls: list[list[Any]] = []
    cancels: list[list[Any]] = []
    # The TS's je-N, by the verifikat the fake engine answered with.
    names: dict[str | None, str] = {}

    async def find_fiscal_period(*_: Any) -> str:
      return PERIOD

    async def create_journal_entry(
      *args: Any,
      _calls: list[list[Any]] = calls,
      _names: dict[str | None, str] = names,
      _index: int = index,
      _scenario: Scenario = scenario,
      **kwargs: Any,
    ) -> Any:
      _calls.append([*left_out(args), *([kwargs] if kwargs else [])])
      lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in args[3]["lines"]]
      entry, _ = await insert_entry(session, UUID(COMPANY), UUID(USER), period, lines, entry_date=date.fromisoformat(_scenario.day))
      _names[str(entry)] = f"je-{_index}"
      if _scenario.lose_race:
        await session.execute(text("UPDATE supplier_invoices SET status = 'paid' WHERE id = CAST(:i AS uuid)"), {"i": _scenario.invoice["id"]})
      return {**args[3], "id": str(entry)}

    async def cancel_orphaned_entry(
      session_: Any,
      company_id: Any,
      user_id: Any,
      entry_id: str,
      *,
      gap_explanation: str,
      _cancels: list[list[Any]] = cancels,
      _names: dict[str | None, str] = names,
    ) -> None:
      _cancels.append(record_engine_call([session_, company_id, user_id, _names[entry_id], {"gapExplanation": gap_explanation}]))

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    monkeypatch.setattr(engine, "cancel_orphaned_entry", cancel_orphaned_entry)
    result = await match_module.book_supplier_bank_match(
      session,
      {
        "transaction": {
          "id": transaction_id(index),
          "date": scenario.day,
          "amount": scenario.amount,
          "currency": scenario.currency,
          "amount_sek": scenario.amount_sek,
          "cash_account_id": CASH_ACCOUNT,
          "document_id": None,
          "journal_entry_id": None,
        },
        "invoice": scenario.invoice,
        "userId": USER,
        "companyId": COMPANY,
        "log": structlog.get_logger("test"),
        "customLines": scenario.custom_lines,
        "match": {"action": scenario.action, "method": "manual_confirm", "confidence": 1},
        "linkBasis": scenario.link_basis or {"basis": "user_confirmed"},
      },
    )
    recorded = {"name": scenario.name, "calls": [as_recorded(record_engine_call(c)) for c in calls], "cancels": cancels}
    outcome: dict[str, Any] = {"ok": False, "code": result.get("code")}
    if result["ok"]:
      outcome = {"ok": True, "journalEntryId": names[result["journalEntryId"]], "settledAmount": float(result["plan"]["settledAmount"])}
    out.append({**recorded, "outcome": outcome, "events": await events_of(session, event_ids(recorded))})
    await run.rollback()
  return out


class TestSupplierBankMatchEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    with event_inserts((await session.connection()).sync_connection) as inserts:
      runs = await run_scenarios(session, monkeypatch, period)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "cancels": r["cancels"], "outcome": r["outcome"]} for r in runs]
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
      assert run["cancels"] == before["cancels"], name
      assert len(run["calls"]) == len(before["calls"]), name
      assert len(run["events"]) == len(before["calls"]), name
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        assert trim_trailing_undefined(before_call)[0] == 4, name
        assert call[0] == 7, name
        assert call[1:5] == before_call[1:5], name
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], name
        assert event_links_of(call) == [{"id": run["events"][0]["id"], "role": "produced", "onFailure": "log"}], name

  async def test_with_posting_events_shadow_a_refused_event_write_still_books_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch, period)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert await run_scenarios(session, monkeypatch, period, refuse_event=True) == off

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_match_before_the_engine_is_called(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, monkeypatch, period, refuse_event=True):
      assert run["calls"] == [], run["name"]
      assert run["cancels"] == [], run["name"]
      assert run["outcome"]["ok"] is False, run["name"]

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await seed(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, monkeypatch, period)

    def events(prefix: str) -> list[dict[str, Any]]:
      return next(r for r in runs if r["name"].startswith(prefix))["events"]

    [paid] = events("accrual: a SEK row pays a registered invoice in full")
    matches(
      paid,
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
        "evidence": {"direction": "out", "link_basis": "user_confirmed"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.supplier-payment-lines@", paid["mapping_version"])
    moms = [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}]
    # The debt settled and the link basis are Fortknox's own check here: the TS read them off the generated rows only.
    own_rows = {"amount": 1500, "amount_sek": 1500, "mapping_version": None, "evidence": {"direction": "out", "link_basis": "user_confirmed"}}
    for prefix, expected in (
      # The debt settled is the invoice's öre total; the bank paid whole kronor.
      ("accrual: a whole-krona SEK row", {"amount": 1499.6, "amount_sek": 1500}),
      ("accrual: a SEK row paying more than owed", {"amount": 1500, "amount_sek": 1525}),
      ("accrual: an EUR row", {"currency": "EUR", "amount": 200, "amount_sek": 2311.4}),
      ("accrual: a partial SEK payment", {"amount": 500, "amount_sek": 500}),
      ("cash: a never-booked domestic invoice", {"tax_amounts": moms}),
      # The person's own rows: no rule source; the payment leg on the row's own account.
      ("custom lines: the person's own rows on a registered invoice", own_rows),
      ("custom lines: the person's own kontantmetoden rows", {"mapping_version": None, "tax_amounts": moms}),
      (
        "the debit of a signed bank payment order",
        {
          "evidence": {
            "direction": "out",
            "link_basis": "rule_ocr_reference",
            "link_evidence": {"rule_id": "payment_order_debit", "reference": "PO-1"},
          }
        },
      ),
    ):
      [event] = events(prefix)
      matches(event, expected)
    # The lost race's verifikat had its event before the cancel.
    assert len(events("a concurrent settlement wins")) == 1
    assert events("custom lines that do not balance") == []
