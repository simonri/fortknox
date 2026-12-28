"""Port of src/lib/reports/__tests__/vat-settlement-booking.engine-input.test.ts: what book_vat_settlement hands the engine, against the
fixture Accounted recorded before its producer went through the posting port (copied verbatim), and the event the port records of
it while POSTING_EVENTS is on. The proposals are fixed: the producer's input is what is pinned, not the builder.

TestBooking books the server's own proposal through the real engine; the refusals of the API doors are public_api.api.10's
(vat-settlement.test.ts)."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping import engine
from api.public_v1 import service as public_v1
from api.reports import vat_settlement
from api.reports.vat_settlement import VatSettlementProposal
from api.reports.vat_settlement_booking import book_vat_settlement, get_vat_settlement_proposal, vat_settlement_source_id
from api.settings import settings
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.posting_port_doubles import events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, left_out, record_engine_call, seed_recorded_company, without_event_links
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = json.loads((Path(__file__).parent / "vat_settlement_booking.engine-input.json").read_text(), parse_float=Decimal)
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
FISCAL_PERIOD = "00000000-0000-4000-8000-00000000f001"


def proposed(name: str, period: tuple[Any, int, int, str, str], label: str, filed_net: int, **overrides: Any) -> VatSettlementProposal:
  """A fixed proposal: the lines the fixture's verifikat has."""
  [recorded] = [case["createJournalEntry"][0][4] for case in FIXTURE if case["name"] == name]
  period_type, year, number, start, end = period
  proposal: Any = {
    "period": {"type": period_type, "year": year, "period": number, "start": start, "end": end},
    "period_label": label,
    "entry_date": recorded["entry_date"],
    "entry_date_reason": None,
    "description": f"Momsredovisning {label}",
    "lines": recorded["lines"],
    "filed_net": Decimal(filed_net),
    "rounding_amount": Decimal(0),
    "is_empty": False,
    "partly_settled": False,
    "existing_entries": [],
    **overrides,
  }
  return proposal


PAYABLE = "quarter with moms att betala"
REFUND = "quarter with moms att återfå and öresutjämning"
YEARLY = "helårsmoms with reverse charge, moved past a closed year, a draft already there"
DRAFT = {
  "id": "00000000-0000-4000-8000-0000000d0001",
  "status": "draft",
  "entry_date": "2026-01-01",
  "source_type": "vat_settlement",
  "voucher_series": None,
  "voucher_number": None,
}
SCENARIOS: list[tuple[str, dict[str, Any], VatSettlementProposal]] = [
  (
    PAYABLE,
    {"period_type": "quarterly", "year": 2026, "period": 1},
    proposed(PAYABLE, ("quarterly", 2026, 1, "2026-01-01", "2026-03-31"), "Kvartal 1 2026", 2000),
  ),
  (
    REFUND,
    {"period_type": "quarterly", "year": 2026, "period": 2},
    proposed(REFUND, ("quarterly", 2026, 2, "2026-04-01", "2026-06-30"), "Kvartal 2 2026", -4750, rounding_amount=Decimal("0.1")),
  ),
  (
    YEARLY,
    {"period_type": "yearly", "year": 2025, "period": 1, "fiscal_period_id": FISCAL_PERIOD},
    proposed(YEARLY, ("yearly", 2025, 1, "2025-01-01", "2025-12-31"), "År 2025", 7000, entry_date_reason="period_closed", existing_entries=[DRAFT]),
  ),
]


@dataclass
class Run:
  name: str
  calls: list[list[Any]]
  events: list[dict[str, Any]]
  attempts: int

  @property
  def recorded(self) -> dict[str, Any]:
    return {"name": self.name, "createJournalEntry": self.calls}


type Scenarios = Callable[[], Awaitable[list[Run]]]


@pytest_asyncio.fixture
async def scenarios(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Scenarios:
  await seed_recorded_company(session, COMPANY, USER)
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed, closed_at)
      VALUES (:id, :u, :c, '2025', '2025-01-01', '2025-12-31', true, now())
    """),
    {"id": FISCAL_PERIOD, "u": USER, "c": COMPANY},
  )
  ctx = LedgerOperationContext(session, COMPANY, structlog.get_logger("test"), USER)  # type: ignore[arg-type]

  async def unlocked(*_: Any) -> dict[str, Any]:
    return {"locked": False}

  async def found(*_: Any) -> str:
    return FISCAL_PERIOD

  monkeypatch.setattr(public_v1, "check_period_lock", unlocked)
  monkeypatch.setattr(engine, "find_fiscal_period", found)

  async def run(name: str, asked: dict[str, Any], proposal: VatSettlementProposal) -> Run:
    calls: list[list[Any]] = []

    async def built(*_: Any, **__: Any) -> VatSettlementProposal:
      return proposal

    async def create_journal_entry(*args: Any) -> dict[str, Any]:
      calls.append(record_engine_call(left_out(args)))
      return {"id": "je", "voucher_series": "A", "voucher_number": 1, "entry_date": args[3]["entry_date"]}

    monkeypatch.setattr(vat_settlement, "build_vat_settlement_proposal", built)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    async with session.begin_nested() as savepoint:
      with event_inserts((await session.connection()).sync_connection) as attempts:
        outcome = await book_vat_settlement(ctx, asked)  # type: ignore[arg-type]
      assert outcome.ok, outcome
      assert [w["code"] for w in outcome.warnings] == (["VAT_SETTLEMENT_DRAFT_EXISTS"] if name == YEARLY else [])
      events = await events_of(session, COMPANY)
      await savepoint.rollback()
    return Run(name, calls, events, len(attempts))

  async def run_all() -> list[Run]:
    return [await run(*scenario) for scenario in SCENARIOS]

  return run_all


class TestEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await scenarios()
    assert [run.recorded for run in runs] == FIXTURE
    assert [run.attempts for run in runs] == [0, 0, 0]

  async def test_shadow_hands_it_the_same_arguments_plus_only_the_event_link(self, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    for run, before in zip(await scenarios(), FIXTURE, strict=True):
      [call], [event] = run.calls, run.events
      assert call[0] == 7
      assert [without_event_links(call)] == before["createJournalEntry"]
      assert event_links_of(call) == [{"id": event["id"], "role": "produced", "onFailure": "log"}]

  async def test_shadow_posts_with_exactly_the_off_call_when_the_event_is_refused(
    self, session: AsyncSession, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    async with refuse(session, "business_events", "INSERT", "business_events refused", "42501"):
      runs = await scenarios()
    assert [run.recorded for run in runs] == FIXTURE
    # The write was tried once per posting, and refused.
    assert [(run.attempts, run.events) for run in runs] == [(1, [])] * 3

  async def test_records_what_happened_in_business_terms(self, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    [[payable], [refund], [yearly]] = [run.events for run in await scenarios()]
    assert payable == {
      **payable,
      "kind": "vat.settled",
      "category": "se.tax.settlement",
      "occurred_on": "2026-03-31",
      "subject_type": None,
      "party_type": None,
      "currency": "SEK",
      "amount": 2000,
      "amount_sek": 2000,
      "tax_amounts": [],
      "evidence": {"direction": "out", "link_basis": "user_created"},
      "pending_operation_id": None,
      "jurisdiction": "SE",
    }
    assert payable["mapping_version"].startswith("se.vat-settlement@")
    assert (refund["occurred_on"], refund["amount"], refund["evidence"]["direction"]) == ("2026-06-30", 4750, "in")
    # The act is the period's settlement: dated the period's end, not the day the verifikat moved to.
    assert (yearly["occurred_on"], yearly["amount"], yearly["evidence"]["direction"]) == ("2025-12-31", 7000, "out")


Q1 = {"period_type": "quarterly", "year": 2026, "period": 1}


@pytest_asyncio.fixture
async def ctx(books: Books, accounted_sql: None, monkeypatch: pytest.MonkeyPatch) -> LedgerOperationContext:
  """A quarter with 2 500,75 of output VAT and 1 000,50 of input VAT."""
  fake_engine_owner_stubs(monkeypatch)
  await books.accounts(k2611="Utgående moms", k2641="Ingående moms", k2650="Redovisningskonto för moms", k3740="Öresutjämning")
  await books.verifikat("2026-02-10", ("1930", "11503.25", 0), ("2641", "1000.5", 0), ("2611", 0, "2500.75"), ("3001", 0, 10003))
  return LedgerOperationContext(books.session, books.company_id, structlog.get_logger("test"), books.user_id)


class TestBooking:
  async def test_the_view_carries_the_status_and_the_bytes_the_ts_hashed(self, ctx: LedgerOperationContext) -> None:
    view = (await get_vat_settlement_proposal(ctx, Q1)).data  # type: ignore[arg-type]
    canonical = (
      '{"start":"2026-01-01","end":"2026-03-31","entry_date":"2026-03-31",' + '"lines":[["2611",2500.75,0],["2641",0,1000.5],["2650",0,1500],["3740",0,0.25]]}'
    )
    assert (view["booking_status"], view["fingerprint"]) == ("none", hashlib.sha256(canonical.encode()).hexdigest())

  async def test_books_the_reviewed_proposal_once(self, ctx: LedgerOperationContext) -> None:
    view = (await get_vat_settlement_proposal(ctx, Q1)).data  # type: ignore[arg-type]
    booked = await book_vat_settlement(ctx, {**Q1, "expected_fingerprint": view["fingerprint"]})  # type: ignore[arg-type]
    assert booked.ok, booked
    assert booked.data == {
      "journal_entry_id": ANY,
      "voucher_series": ANY,
      "voucher_number": ANY,
      "entry_date": "2026-03-31",
      "period_label": "Kvartal 1 2026",
      "filed_net": 1500,
      "rounding_amount": Decimal("0.25"),
    }
    stored = await ctx.session.execute(
      text("SELECT status, source_type, source_id::text AS source_id FROM journal_entries WHERE id = CAST(:id AS uuid)"),
      {"id": booked.data["journal_entry_id"]},
    )
    key = vat_settlement_source_id(ctx.company_id, {"start": "2026-01-01", "end": "2026-03-31"})
    assert dict(stored.mappings().one()) == {"status": "posted", "source_type": "vat_settlement", "source_id": key}

    again = await book_vat_settlement(ctx, Q1)  # type: ignore[arg-type]
    named = {key: booked.data[key] for key in ("journal_entry_id", "voucher_series", "voucher_number", "entry_date")}
    assert (again.ok, again.code, again.details) == (False, "VAT_SETTLEMENT_ALREADY_BOOKED", {**named, "posted_settlements": [named]})

  async def test_a_booking_that_lost_the_race_names_the_winner(self, ctx: LedgerOperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = (await get_vat_settlement_proposal(ctx, Q1)).data  # type: ignore[arg-type]

    async def read_before_the_other_posted(*_: Any, **__: Any) -> Any:
      return proposal

    monkeypatch.setattr(vat_settlement, "build_vat_settlement_proposal", read_before_the_other_posted)
    winner = await book_vat_settlement(ctx, Q1)  # type: ignore[arg-type]
    loser = await book_vat_settlement(ctx, Q1)  # type: ignore[arg-type]
    assert loser.code == "VAT_SETTLEMENT_ALREADY_BOOKED"
    assert loser.details["journal_entry_id"] == winner.data["journal_entry_id"]
    assert "posted_settlements" not in loser.details

  async def test_a_dry_run_previews_the_verifikat_and_writes_nothing(self, books: Books, ctx: LedgerOperationContext) -> None:
    outcome = await book_vat_settlement(ctx, Q1, dry_run=True)  # type: ignore[arg-type]
    assert (outcome.ok, outcome.dry_run) == (True, True)
    entry = outcome.preview["journal_entry"]
    assert (entry["fiscal_period_id"], entry["balanced"], entry["total_debit"]) == (str(books.period_id), True, Decimal("2500.75"))
    assert outcome.preview["draft_settlement_journal_entry_id"] is None
    count = await ctx.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": ctx.company_id})
    assert count.scalar_one() == 1

  @pytest.mark.parametrize(
    ("asked", "code", "details"),
    [
      ({**Q1, "period": 2}, "VAT_SETTLEMENT_EMPTY", None),
      ({**Q1, "expected_fingerprint": "0" * 64}, "VAT_SETTLEMENT_PROPOSAL_CHANGED", {"fingerprint": ANY}),
      ({**Q1, "period_type": "yearly", "fiscal_period_id": COMPANY}, "FISCAL_PERIOD_NOT_FOUND", {"period_id": COMPANY}),
      ({**Q1, "period_type": "yearly", "year": 2024}, "VAT_REPORT_FISCAL_YEAR_NOT_FOUND", None),
    ],
  )
  async def test_refuses(self, ctx: LedgerOperationContext, asked: Any, code: str, details: Any) -> None:
    outcome = await book_vat_settlement(ctx, asked)
    assert (outcome.ok, outcome.code, outcome.details) == (False, code, details)

  async def test_refuses_a_date_no_open_fiscal_year_covers(self, books: Books, ctx: LedgerOperationContext) -> None:
    await insert_fiscal_period(books.session, books.user_id, books.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await books.verifikat("2027-02-10", ("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000))
    outcome = await book_vat_settlement(ctx, {**Q1, "year": 2027})  # type: ignore[arg-type]
    assert (outcome.code, outcome.details) == ("VAT_SETTLEMENT_NO_FISCAL_PERIOD", {"entry_date": "2027-03-31"})
