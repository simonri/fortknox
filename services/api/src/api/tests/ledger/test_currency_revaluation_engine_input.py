"""Port of src/lib/bookkeeping/__tests__/currency-revaluation.engine-input.test.ts (4 cases), next to its subject
(currency-revaluation.ts is ledger's; the test row is bookkeeping.delta.10's).

Posting port, step 2g: what execute_currency_revaluation hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/currency_revaluation.engine-input.json, copied verbatim), which was taken
before the producer went through the port. Every argument of create_journal_entry is recorded, so an extra argument or
a changed input fails here. The TS mocked the ledgers and the Riksbanken rate with fixed rows; here the invoices are
real rows (one company per scenario, as each TS scenario had a fresh mock), the rate is faked, and the ids recorded are
mapped to the fixture's.

The TS's other three cases run the scenarios with POSTING_EVENTS=shadow (the event link, a refused event write, the
business terms of each event). The posting port and its mode are bookkeeping.api.18 (api.bookkeeping.posting_mode is
a stub), so they are needs_stub on it.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.agent.commit_scope import run_in_operation_commit
from api.bookkeeping import service as bookkeeping_service
from api.currency import revaluation, riksbanken
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_accruals_route_engine_input import BUSINESS_TERMS, UUID_RE, events_of
from api.tests.fixtures.engine_input import event_links_of, record_engine_call, without_event_links
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.ledger.test_currency_revaluation import insert_invoice, insert_supplier_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "currency_revaluation.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
FISCAL_PERIOD = "00000000-0000-4000-8000-00000000f001"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"


def _invoice(currency: str, total: int, rate: float) -> dict[str, Any]:
  return {"invoice_date": "2025-11-20", "status": "sent", "currency": currency, "exchange_rate": rate, "total": total, "paid_amount": 0}


def _supplier_invoice(currency: str, total: int, rate: float) -> dict[str, Any]:
  return {"invoice_date": "2025-12-05", "status": "registered", "currency": currency, "exchange_rate": rate, "total": total, "remaining_amount": total}


SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "a EUR receivable valued up and a USD payable valued up: a gain and a loss in one verifikat",
    "invoices": [_invoice("EUR", 1000, 11)],
    "supplier_invoices": [_supplier_invoice("USD", 2000, 10)],
    "rates": {"EUR": "11.5", "USD": "10.5"},
  },
  {
    "name": "a EUR receivable valued down: a loss only",
    "invoices": [_invoice("EUR", 2500, 11.8)],
    "supplier_invoices": [],
    "rates": {"EUR": "11.5"},
  },
  {
    "name": "a USD payable valued down, called without a user (the posting falls back to the company id): a gain only",
    "user": None,
    "invoices": [],
    "supplier_invoices": [_supplier_invoice("USD", 400, 10.75)],
    "rates": {"USD": "10.5"},
  },
]


def _number(value: Any) -> Any:
  if isinstance(value, Decimal):
    return float(value)
  return str(value)


def _as_recorded(value: Any, ids: dict[str, str]) -> Any:
  """The call as JSON records it (amounts as numbers), with this run's company, user and period ids as the fixture's."""
  recorded = json.dumps(value, default=_number, ensure_ascii=False)
  for real, fixture in ids.items():
    recorded = recorded.replace(real, fixture)
  return json.loads(recorded)


async def run_scenarios(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    company = await make_company(session, user)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, accounting_method, defer_invoice_booking) VALUES (:c, 'accrual', false)
        ON CONFLICT (company_id) DO NOTHING
      """),
      {"c": company},
    )
    booked_in = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    booked, _ = await insert_entry(session, company, user.id, booked_in, [("1510", 100, 0), ("3001", 0, 100)], entry_date=date(2025, 11, 20))
    for row in scenario["invoices"]:
      await insert_invoice(session, company, user, journal_entry_id=booked, **row)
    for row in scenario["supplier_invoices"]:
      await insert_supplier_invoice(session, company, user, registration_journal_entry_id=booked, **row)

    calls: list[list[Any]] = []

    async def create(*args: Any, calls: list[list[Any]] = calls, index: int = index) -> dict[str, Any]:
      calls.append(record_engine_call(list(args)))
      return {"id": f"je-{index}", "voucher_series": "A", "voucher_number": index + 1, "entry_date": args[3]["entry_date"]}

    async def rate(currency: str, day: Any = None, session: Any = None, rates: dict[str, str] = scenario["rates"]) -> Any:
      return None if currency not in rates else {"currency": currency, "rate": Decimal(rates[currency]), "date": "2025-12-31"}

    monkeypatch.setattr(bookkeeping_service, "create_journal_entry", create)
    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", rate)
    user_id = scenario.get("user", user.id)
    result = await revaluation.execute_currency_revaluation(session, company, "2025-12-31", booked_in, user_id)
    assert result is not None, scenario["name"]
    ids = {str(company): COMPANY, str(user.id): USER, str(booked_in): FISCAL_PERIOD}
    out.append({"name": scenario["name"], "createJournalEntry": _as_recorded(calls, ids), "period": str(booked_in)})
  return out


def fixture() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


class TestExecuteCurrencyRevaluationEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = await run_scenarios(session, user, monkeypatch)
    assert [{"name": r["name"], "createJournalEntry": r["createJournalEntry"]} for r in runs] == fixture()

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, user, monkeypatch)
    for run, off_run in zip(shadow, fixture(), strict=True):
      [call] = run["createJournalEntry"]
      assert without_event_links(call) == off_run["createJournalEntry"][0], run["name"]
      [link] = event_links_of(call)
      assert UUID_RE.match(link["id"]), run["name"]
      assert {k: v for k, v in link.items() if k != "id"} == {"role": "produced", "onFailure": "log"}
      assert [e["id"] for e in await events_of(session, [link["id"]])] == [link["id"]], run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS refused the business_events insert (42501) and also counted one attempted event write per posting; the
    # database refuses it here, so the attempts are not counted.
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, user, monkeypatch)
    assert [run["createJournalEntry"] for run in refused] == [run["createJournalEntry"] for run in fixture()]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, user, monkeypatch)
    events = [(await events_of(session, [event_links_of(run["createJournalEntry"][0])[0]["id"]]))[0] for run in runs]
    # A gain of 500 on the receivable and a loss of 1 000 on the payable: a net loss of 500.
    assert {k: events[0][k] for k in BUSINESS_TERMS} == {
      "kind": "ledger.currency_revaluation",
      "category": "finance.banking",
      "occurred_on": "2025-12-31",
      "subject_type": "fiscal_period",
      "subject_id": runs[0]["period"],
      "party_type": None,
      "currency": "SEK",
      "amount": 500,
      "amount_sek": 500,
      "tax_amounts": [],
      "evidence": {"link_basis": "user_created"},
      "pending_operation_id": None,
      "jurisdiction": "SE",
    }
    assert events[0]["mapping_version"].startswith("se.currency-revaluation@")
    assert [(e["amount"], e["amount_sek"]) for e in events[1:]] == [(750, 750), (100, 100)]

    # Approved from a staged run_currency_revaluation: the event names the operation.
    operation = "00000000-0000-4000-8000-0000000c0001"
    staged = await run_in_operation_commit(operation, lambda: run_scenarios(session, user, monkeypatch))
    [first] = await events_of(session, [event_links_of(staged[0]["createJournalEntry"][0])[0]["id"]])
    assert first["evidence"]["link_basis"] == "agent_proposed_user_approved"
    assert first["evidence"]["link_evidence"] == {"pending_operation_id": operation}
    assert first["pending_operation_id"] == operation
