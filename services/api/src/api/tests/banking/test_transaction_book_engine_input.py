"""Port of src/app/api/transactions/[id]/book/__tests__/route.engine-input.test.ts (5): what the single bank-line booking
door (POST /transactions/{id}/book) hands the engine, recorded call by call and compared with Accounted's committed
fixture (book.engine-input.json beside this file, copied verbatim).

The rows are database rows, so the run's ids are recorded as the fixture spells them; the engine's create_journal_entry
and reverse_entry are replaced by recorders. The POSTING_EVENTS cases wait for the posting port (bookkeeping.api.18).
"""

import json
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent.suggestion_log import record as suggestion_log
from api.bookkeeping import engine
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, insert_transaction, refuse, replica
from api.tests.fixtures.engine_input import UNDEFINED, event_links_of, record_engine_call, without_event_links
from api.transactions import endpoints as tx_endpoints
from api.transactions import skattekonto_tax_double
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE: list[dict[str, Any]] = json.loads((Path(__file__).parent / "book.engine-input.json").read_text())
POSTING_PORT = pytest.mark.needs_stub("api.bookkeeping.posting_mode.posting_events_mode")

COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
CASH_ACCOUNT = "00000000-0000-4000-8000-00000000ca01"
SIBLING_ACCOUNT = "00000000-0000-4000-8000-00000000ca02"


def fixture_transaction_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000a{index + 1:04d}"


@dataclass(frozen=True)
class Scenario:
  day: date
  description: str
  lines: list[dict[str, Any]]
  amount: float = -1250
  columns: dict[str, Any] = field(default_factory=dict)
  body: dict[str, Any] = field(default_factory=dict)
  rule_version: str | None = None
  series: str | None = None
  repointed: bool = False
  stale_pointer: bool = False
  link: str | None = None


def line(account: str, debit: float, credit: float, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, **extra}


OFFICE = [line("6110", 1250, 0), line("1930", 0, 1250)]
# In the fixture's order, which names them.
SCENARIOS = [
  Scenario(date(2026, 9, 14), "Programvarulicens", [line("5420", 1000, 0), line("2641", 250, 0), line("1930", 0, 1250)]),
  Scenario(
    date(2026, 9, 15),
    "Konsultuppdrag",
    [line("1930", 10000, 0), line("3041", 0, 8000), line("2611", 0, 2000, line_description="Utgående moms 25 %")],
    amount=10000,
    rule_version="bank-proposals.1+a38016f12abc",
    series="B",
  ),
  Scenario(
    date(2026, 9, 16),
    "Hotell Berlin",
    [line("5800", 1150.25, 0), line("1930", 0, 1150.25)],
    amount=-100,
    columns={"currency": "EUR", "amount_sek": -1150.25, "exchange_rate": 11.5025},
    body={"voucher_series": "C"},
  ),
  Scenario(date(2026, 9, 17), "Kontorsmaterial", OFFICE, repointed=True, stale_pointer=True),
  Scenario(date(2026, 9, 18), "Kontorsmaterial", OFFICE, link="lost"),
  Scenario(date(2026, 9, 19), "Kontorsmaterial", OFFICE, link="error"),
]


@dataclass
class Run:
  name: str
  transaction_id: str
  calls: list[list[Any]] = field(default_factory=list)
  reversals: list[list[Any]] = field(default_factory=list)
  outcome: dict[str, Any] = field(default_factory=dict)
  events: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def scenarios(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Any:
  async def run_one(index: int, s: Scenario, cash_account: UUID, sibling: UUID) -> Run:
    stale = None
    if s.stale_pointer:
      stale = await posted_entry(session, company, user)
      async with replica(session):
        await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": stale})
    async with replica(session):
      # The account the row settles on holds 1930 in the row's currency, as the link's bank-anchor guard requires.
      settling, other = (sibling, cash_account) if s.repointed else (cash_account, sibling)
      for account, ledger in ((other, f"{1931 + index}"), (settling, "1930")):
        await session.execute(
          text("UPDATE cash_accounts SET ledger_account = :l, currency = :cur WHERE id = :id"),
          {"l": ledger, "cur": s.columns.get("currency", "SEK"), "id": account},
        )
      tx_id = await insert_transaction(
        session, company, user.id, amount=s.amount, tx_date=s.day, cash_account_id=cash_account, journal_entry_id=stale, **s.columns
      )
    run = Run(FIXTURE[index]["name"], str(tx_id))
    entry_id = await posted_entry(session, company, user, [(ln["account_number"], ln["debit_amount"], ln["credit_amount"]) for ln in s.lines])
    ids = {
      str(company): COMPANY,
      str(user.id): USER,
      str(tx_id): fixture_transaction_id(index),
      str(entry_id): f"je-{index}",
      str(cash_account): CASH_ACCOUNT,
      str(sibling): SIBLING_ACCOUNT,
    }

    def spelled(value: Any) -> Any:
      if isinstance(value, dict):
        return {k: spelled(v) for k, v in value.items()}
      if isinstance(value, list):
        return [spelled(v) for v in value]
      return ids.get(str(value), value) if isinstance(value, (str, UUID)) else value

    def options(kwargs: dict[str, Any]) -> list[Any]:
      given = {{"business_event": "businessEvent"}.get(k, k): v for k, v in kwargs.items() if v is not None and v is not False}
      return [given] if given else []

    async def create(client_: Any, company_id: Any, user_id: Any, input_: Any, method: Any = None, rule_version: Any = None, **kwargs: Any) -> Any:
      rest = [UNDEFINED if a is None else a for a in (method, rule_version)]
      run.calls.append(record_engine_call([client_, *(spelled(a) for a in (company_id, user_id, input_)), *rest, *options(kwargs)]))
      if s.link == "lost":
        winner = await posted_entry(session, company, user)
        async with replica(session):
          await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": tx_id})
      return {"id": str(entry_id), **input_}

    async def reverse_entry(client_: Any, *args: Any, **kwargs: Any) -> Any:
      run.reversals.append(record_engine_call([client_, *(spelled(a) for a in args), *options(kwargs)]))
      return {"id": f"storno-{args[2]}", "status": "posted"}

    async def snapshot(_session: Any, company_id: Any, _ids: Any) -> dict[str, Any]:
      return {"companyId": company_id, "byTransaction": {}} | ({"ruleVersion": s.rule_version} if s.rule_version else {})

    async def nothing(*_args: Any, **_kw: Any) -> None:
      return None

    async def guard(*_args: Any) -> dict[str, Any]:
      return {"refusedLedger": None, "repointCashAccountId": str(sibling) if s.repointed else None}

    async def series(*_args: Any) -> str | None:
      return s.series

    async def settlement(*_args: Any) -> str:
      return "1930"

    async with AsyncExitStack() as stack:
      with monkeypatch.context() as patch:
        patch.setattr(engine, "create_journal_entry", create)
        patch.setattr(engine, "reverse_entry", reverse_entry)
        patch.setattr(suggestion_log, "snapshot_suggestions", snapshot)
        patch.setattr(suggestion_log, "record_decisions", nothing)
        patch.setattr(skattekonto_tax_double, "detect_booking_duplicate", nothing)
        patch.setattr(tx_endpoints.cash_accounts, "guard_booked_counter_lines", guard)
        patch.setattr(tx_endpoints, "resolve_cash_account_voucher_series", series)
        patch.setattr(tx_endpoints, "resolve_settlement_account", settlement)
        patch.setattr(tx_endpoints.inbox_underlag, "propagate_underlag_for_booked_transaction", nothing)
        if s.link == "error":
          await stack.enter_async_context(refuse(session, "transactions", "UPDATE", "update refused", "42501"))
        body = {"fiscal_period_id": PERIOD, "entry_date": s.day.isoformat(), "description": s.description, "lines": s.lines, **s.body}
        res = await client.post(f"/transactions/{tx_id}/book", json=body)
    answer = res.json()
    error = answer.get("error")
    run.outcome = {
      "status": res.status_code,
      "journal_entry_id": spelled(answer.get("journal_entry_id")),
      "error": error.get("code") if isinstance(error, dict) else None,
    }
    events = await session.execute(
      text("SELECT * FROM business_events WHERE company_id = :c AND subject_id = :t ORDER BY created_at"), {"c": company, "t": str(tx_id)}
    )
    run.events = [dict(e) for e in events.mappings().all()]
    return run

  accounts: list[UUID] = []

  async def run_all() -> list[Run]:
    if not accounts:
      accounts.extend([await insert_cash_account(session, company, ledger_account=ledger) for ledger in ("1930", "1939")])
    return [await run_one(i, s, *accounts) for i, s in enumerate(SCENARIOS)]

  return run_all


def recorded(run: Run) -> dict[str, Any]:
  return {"name": run.name, "calls": run.calls, "reversals": run.reversals, "outcome": run.outcome}


class TestBookEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, scenarios: Any) -> None:
    runs = await scenarios()
    for run, expected in zip(runs, FIXTURE, strict=True):
      assert recorded(run) == expected
    assert [event for run in runs for event in run.events] == []

  @POSTING_PORT
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, scenarios: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await scenarios()
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    for run, before in zip(await scenarios(), off, strict=True):
      assert run.outcome == before.outcome
      assert [without_event_links(call) for call in run.calls] == before.calls
      assert [without_event_links(call) for call in run.reversals] == before.reversals
      assert len(run.events) == len(before.calls) + len(before.reversals)
      ids = [str(e["id"]) for e in run.events]
      assert [event_links_of(call) for call in run.calls] == [[{"id": ids[0], "role": "produced", "onFailure": "log"}]] * len(run.calls)
      assert [event_links_of(call) for call in run.reversals] == [[{"id": ids[-1], "role": "reversal", "onFailure": "log"}]] * len(run.reversals)

  @POSTING_PORT
  async def test_with_posting_events_shadow_a_refused_event_write_still_books_and_reverses_with_exactly_the_off_calls(
    self, scenarios: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await scenarios()
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    async with refuse(session, "business_events", "INSERT", "business_events refused", "42501"):
      refused = await scenarios()
    assert [recorded(run) for run in refused] == [recorded(run) for run in off]

  @POSTING_PORT
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_booking_before_the_engine_is_called(
    self, scenarios: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    async with refuse(session, "business_events", "INSERT", "business_events refused", "42501"):
      for run in await scenarios():
        assert (run.calls, run.reversals) == ([], [])
        assert run.outcome["status"] >= 400

  @POSTING_PORT
  async def test_records_what_happened_in_business_terms(self, scenarios: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    withdrawal, deposit, foreign, _, lost, failed = await scenarios()
    expected = {
      "kind": "bank.categorized",
      "category": None,
      "occurred_on": date(2026, 9, 14),
      "subject_type": "transaction",
      "party_type": None,
      "party_id": None,
      "currency": "SEK",
      "amount": 1250,
      "amount_sek": 1250,
      "tax_amounts": [],
      "mapping_version": None,
      "jurisdiction": "SE",
    }
    booked = withdrawal.events[0]
    assert {key: booked[key] for key in expected} == expected
    assert str(booked["subject_id"]) == withdrawal.transaction_id
    assert (booked["evidence"]["direction"], booked["evidence"]["link_basis"]) == ("out", "user_created")
    assert (deposit.events[0]["amount"], deposit.events[0]["evidence"]["direction"]) == (10000, "in")
    assert [float(foreign.events[0][k]) for k in ("amount", "amount_sek")] == [100, 1150.25]
    assert foreign.events[0]["currency"] == "EUR"
    for run in (lost, failed):
      first, storno = run.events
      assert first["kind"] == "bank.categorized"
      assert (storno["kind"], storno["subject_type"], storno["subject_id"], storno["amount"]) == ("ledger.storno", "transaction", first["subject_id"], None)
      assert storno["evidence"]["link_basis"] == "system_derived"
