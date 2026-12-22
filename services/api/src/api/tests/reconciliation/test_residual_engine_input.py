"""src/lib/reconciliation/__tests__/residual.engine-input.test.ts: what the worksheet's residual booking
(bookResidualAndLink) hands the engine, recorded call by call and compared with Accounted's committed fixture
(tests/fixtures/residual.engine-input.json), taken before the booking went through the posting port. Every door books
through this one function.

The rows, the link and the booking are real, where the TS answered canned data; only the refused booking of the last
scenario is replaced. The recorded ids are mapped onto the fixture's. The event cases wait for the posting port
(bookkeeping.api.18): a refused event write is the database refusing the
business_events insert, and the event a call links is its business_event_entries row."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import BookkeepingDatabaseError
from api.reconciliation import actions
from api.reconciliation.residual import book_residual_and_link
from api.tests.fixtures.engine_input import UNDEFINED, record_engine_call, without_event_links
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.fakes import install_fakes
from api.tests.reconciliation.rows import L, cash_account, entry, failing_statements, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "residual.engine-input.json"
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"

COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
MAIN = "00000000-0000-4000-8000-0000000e0100"


def tx_id(index: int, n: int = 1) -> str:
  return f"00000000-0000-4000-8000-0000000a{index * 10 + n:04d}"


@dataclass(frozen=True)
class Scenario:
  name: str
  kind: str
  rows: tuple[tuple[str, date, str], ...]
  # The main verifikat's bank-account net.
  entry_net: int
  entry_date: str | None = None
  description: str | None = None
  refuse: bool = False


SCENARIOS = (
  Scenario("a bank fee on a supplier payment", "bank_fee", (("-1010", date(2026, 8, 5), "Leverantör AB"),), -1000),
  Scenario(
    "interest received on two deposits, own date and text",
    "interest_income",
    (("600", date(2026, 8, 6), "Insättning"), ("412.5", date(2026, 8, 7), "Insättning")),
    1000,
    entry_date="2026-08-31",
    description="Ränta augusti",
  ),
  # Was "on a euro account": a foreign account is refused now (accounted#58, test_residual.py).
  Scenario("öresavrundning on a card payment", "rounding", (("-99.99", date(2026, 8, 8), "Kort"),), -100),
  Scenario(
    "interest expense the engine refuses (a locked period): the links are undone",
    "interest_expense",
    (("-2040", date(2026, 8, 9), "Lån"),),
    -2000,
    refuse=True,
  ),
)


@dataclass
class Run:
  name: str
  postings: list[Any] = field(default_factory=list)
  junction: list[Any] = field(default_factory=list)
  unmatched: int = 0
  outcome: Any = None
  events: list[dict[str, Any]] = field(default_factory=list)
  links: list[tuple[str, str]] = field(default_factory=list)

  def recorded(self) -> dict[str, Any]:
    return {k: getattr(self, k) for k in ("name", "postings", "junction", "unmatched", "outcome")}


def normalised(value: Any, ids: dict[str, str]) -> Any:
  """`value` as the fixture spells it: JSON shapes, numbers as numbers and the run's ids as the fixture's."""
  if isinstance(value, dict):
    return {k: normalised(v, ids) for k, v in value.items()}
  if isinstance(value, (list, tuple)):
    return [normalised(v, ids) for v in value]
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, UUID):
    value = str(value)
  return ids.get(value, value) if isinstance(value, str) else value


async def rows_of(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def run_scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, refuse_event: bool = False, actor: str = "user") -> list[Run]:
  """Every scenario, each in a company of its own inside a savepoint undone after it, so the fixture's transaction ids
  can be used again by the next run."""
  out: list[Run] = []
  for index, scenario in enumerate(SCENARIOS):
    async with session.begin_nested() as nested:
      s = await seed_company(session)
      with monkeypatch.context() as patch:
        if refuse_event:
          async with failing_statements(session, r"INSERT INTO (public\.)?business_events\b", "business_events refused", "42501"):
            out.append(await run_scenario(session, patch, s, index, scenario, actor))
        else:
          out.append(await run_scenario(session, patch, s, index, scenario, actor))
      await nested.rollback()
  return out


async def run_scenario(session: AsyncSession, patch: pytest.MonkeyPatch, s: Seeded, index: int, scenario: Scenario, actor: str) -> Run:
  install_fakes(patch)
  run = Run(scenario.name)
  calls: list[list[Any]] = []
  booked: list[str] = []
  real_create, real_unmatch = engine.create_journal_entry, actions.unmatch_link

  async def create(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any], *rest: Any, **options: Any) -> Any:
    args = [session, company_id, user_id, input_, *(UNDEFINED if a is None else a for a in rest)]
    calls.append(record_engine_call([*args, *([options] if options else [])]))
    if scenario.refuse:
      raise BookkeepingDatabaseError("commit_entry", "Cannot write to locked/closed fiscal period")
    created = await real_create(session, company_id, user_id, input_, *rest, **options)
    booked.append(str(created["id"]))
    return created

  async def unmatch(*args: Any, **kwargs: Any) -> Any:
    run.unmatched += 1
    return await real_unmatch(*args, **kwargs)

  patch.setattr(engine, "create_journal_entry", create)
  patch.setattr(actions, "unmatch_link", unmatch)

  cash = await cash_account(session, s.company_id, "1930", is_primary=True)
  tx_ids = [tx_id(index, n + 1) for n in range(len(scenario.rows))]
  for i, (amount, on, description) in zip(tx_ids, scenario.rows, strict=True):
    await transaction(session, s, amount, on, cash_account_id=cash, description=description, transaction_id=UUID(i))
  net = scenario.entry_net
  lines = (L("2440", debit_amount=max(-net, 0), credit_amount=max(net, 0)), L("1930", debit_amount=max(net, 0), credit_amount=max(-net, 0)))
  main = await entry(session, s, 900, lines, on=date(2026, 8, 1), description="Faktura 1234")
  input_: dict[str, Any] = {"external_ids": tx_ids, "journal_entry_id": str(main), "kind": scenario.kind}
  if scenario.entry_date:
    input_["entry_date"] = scenario.entry_date
  if scenario.description:
    input_["description"] = scenario.description

  book: Callable[[], Awaitable[Any]] = lambda: book_residual_and_link(session, s.company_id, s.user_id, f"bank:{cash}", input_)  # noqa: E731
  try:
    outcome = await run_with_actor(CommitActor(type=actor), book)  # type: ignore[arg-type]
  except Exception as err:
    outcome = {"error": type(err).__name__}

  ids = {str(s.company_id): COMPANY, str(s.user_id): USER, str(s.fiscal_period_id): PERIOD, str(main): MAIN, **dict.fromkeys(booked, f"residual-{index}")}
  run.postings = normalised(calls, ids)
  run.outcome = normalised(outcome, ids)
  junction = """
    SELECT user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role, link_basis, link_evidence
      FROM transaction_voucher_links WHERE company_id = :c
  """
  run.junction = normalised(await rows_of(session, junction, c=s.company_id), ids)
  run.events = normalised(await rows_of(session, "SELECT * FROM business_events WHERE company_id = :c ORDER BY created_at, id", c=s.company_id), ids)
  links = await rows_of(
    session,
    """
    SELECT be.business_event_id, be.role FROM business_event_entries be
     WHERE be.company_id = :c AND be.journal_entry_id = ANY(CAST(:booked AS uuid[]))
    """,
    c=s.company_id,
    booked=booked,
  )
  run.links = [(str(link["business_event_id"]), link["role"]) for link in links]
  return run


def matches(actual: dict[str, Any], expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key, recursively."""
  for key, value in expected.items():
    if isinstance(value, dict):
      matches(actual[key], value)
    else:
      assert actual[key] == value, key


class TestReconciliationResidualEngineInput:
  async def test_hands_the_engine_exactly_what_it_got_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(session, monkeypatch)
    assert [r.recorded() for r in runs] == json.loads(FIXTURE.read_text())
    assert [e for r in runs for e in r.events] == []

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_books_with_the_same_call_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, monkeypatch)
    for before, run, scenario in zip(off, shadow, SCENARIOS, strict=True):
      assert (run.junction, run.unmatched, run.outcome) == (before.junction, before.unmatched, before.outcome), run.name
      assert [without_event_links(p) for p in run.postings] == before.postings, run.name
      assert len(run.events) == 1, run.name
      # The refused booking drafts nothing, so its event has no verifikat to link.
      assert run.links == ([] if scenario.refuse else [(run.events[0]["id"], "produced")]), run.name

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_books_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(session, monkeypatch)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, monkeypatch, refuse_event=True)
    assert [r.recorded() for r in refused] == [r.recorded() for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_booking_before_the_engine_and_undoes_the_links(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    refused = await run_scenarios(session, monkeypatch, refuse_event=True)
    for run, scenario in zip(refused, SCENARIOS, strict=True):
      assert (run.postings, run.junction) == ([], []), run.name
      assert run.unmatched == len(scenario.rows), run.name
      assert run.outcome == {"error": "BookkeepingDatabaseError"}, run.name

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_the_residual_as_ledger_manual_of_its_bank_line_filed_under_its_kind(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, monkeypatch)
    common = {"kind": "ledger.manual", "subject_type": "transaction", "currency": "SEK", "party_type": None, "jurisdiction": "SE"}
    matches(
      runs[0].events[0],
      {
        **common,
        "category": "expense.bank_fees",
        "occurred_on": "2026-08-05",
        "subject_id": tx_id(0),
        "amount": 10,
        "amount_sek": 10,
        "evidence": {"direction": "out", "link_basis": "user_created"},
      },
    )
    matches(
      runs[1].events[0],
      {
        **common,
        "category": "finance.banking",
        "occurred_on": "2026-08-31",
        "subject_id": tx_id(1),
        "amount": 12.5,
        "evidence": {"direction": "in"},
      },
    )
    matches(runs[2].events[0], {**common, "category": None, "amount": 0.01})
    for run in runs:
      assert str(run.events[0]["mapping_version"]).startswith("se.reconciliation-residual@")
    # On a key, the caller's own booking is client_asserted.
    on_key = await run_scenarios(session, monkeypatch, actor="api_key")
    matches(on_key[0].events[0], {"evidence": {"link_basis": "client_asserted"}, "actor_type": "api_key"})
