"""Port of src/lib/pos-sales/__tests__/book-day.engine-input.test.ts (4 cases).

Posting port, step 2: what book_pos_sales_day hands the engine, recorded call by call and compared with Accounted's committed
fixture (fixtures/pos_book_day.engine-input.json, copied verbatim), taken before the producer went through the port.

The TS faked the engine's answers. Here the recorded engine runs: every scenario's day is a real row and is really booked, and each
run is rolled back so the next one books the same days again. Only the day report is left out."""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import UUID_RE, as_recorded, events_of, matches
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call, seed_recorded_company
from api.tests.ledger.conftest import insert_account
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.pos_day_model import pos_day, tender, totals, vat_group
from api.tests.webshops.pos_rows import SHA, insert_pos_connection, insert_pos_day
from api.webshop_orders import pos_book_day
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "pos_book_day.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"


@dataclass
class Scenario:
  name: str
  day: dict[str, Any]
  input_: dict[str, Any] = field(default_factory=dict)


SCENARIOS = [
  Scenario("card day at 12 % moms", pos_day()),
  Scenario(
    "mixed tenders, two rates, tips and öresutjämning",
    pos_day(
      businessDate="2026-10-01",
      sales=totals(900, 127.5),
      vatGroups=[vat_group(12, 750, 90), vat_group(25, 150, 37.5)],
      tenders=[tender("card", 900, tips=40, receipts=9), tender("cash", 167.75, receipts=3)],
      tips=40,
      receiptCount=12,
      firstReceiptNumber="2001",
      lastReceiptNumber="2012",
    ),
  ),
  Scenario(
    "a day with a provider issue the person acknowledged",
    pos_day(businessDate="2026-10-02", issues=[{"code": "late_receipts", "message": "Kvitton kom in efter dagsavslut"}]),
    {"acknowledge_issues": True},
  ),
]


def day_id(index: int) -> UUID:
  return UUID(f"00000000-0000-4000-8000-{index + 1:012d}")


@pytest.fixture(autouse=True)
def _no_day_report(monkeypatch: pytest.MonkeyPatch) -> None:
  async def archived(*_: Any, **__: Any) -> str:
    return "doc-1"

  monkeypatch.setattr(pos_book_day, "_archive_day_report", archived)


@pytest_asyncio.fixture(autouse=True)
async def _books(session: AsyncSession) -> None:
  """The recorded company with an open 2026, the accounts of the vouchers and every scenario's day."""
  await seed_recorded_company(session, COMPANY, USER)
  company, user = UUID(COMPANY), UUID(USER)
  year = {"name": "2026", "period_start": date(2026, 1, 1), "period_end": date(2026, 12, 31)}
  await insert(session, "fiscal_periods", id=UUID(PERIOD), user_id=user, company_id=company, **year)
  for account in ("1686", "1910", "3001", "3002", "2611", "2621", "2820", "3740"):
    await insert_account(session, company, user, account)
  connection = await insert_pos_connection(session, company)
  for index, scenario in enumerate(SCENARIOS):
    await insert_pos_day(session, company, connection, scenario.day, id=day_id(index))


async def run_scenarios(session: AsyncSession, *, refuse_event: bool = False) -> list[dict[str, Any]]:
  run = await session.begin_nested()
  if refuse_event:
    await refuse_writes(session, "business_events")
  out: list[dict[str, Any]] = []
  real_draft, real_commit = engine.create_draft_entry, engine.commit_entry
  for index, scenario in enumerate(SCENARIOS):
    drafts: list[list[Any]] = []
    commits: list[list[Any]] = []
    entries: list[str] = []

    async def create_draft_entry(*args: Any, _drafts: list[list[Any]] = drafts, _entries: list[str] = entries) -> Any:
      _drafts.append(list(args))
      entry = await real_draft(*args)
      _entries.append(str(entry["id"]))
      return entry

    async def commit_entry(*args: Any, _commits: list[list[Any]] = commits, _entries: list[str] = entries, _index: int = index) -> Any:
      _commits.append([*args[:3], f"je-{_index}" if [args[3]] == _entries else args[3], *args[4:]])
      return await real_commit(*args)

    with pytest.MonkeyPatch.context() as patch, event_inserts((await session.connection()).sync_connection) as inserts:
      patch.setattr(engine, "create_draft_entry", create_draft_entry)
      patch.setattr(engine, "commit_entry", commit_entry)
      outcome = await pos_book_day.book_pos_sales_day(session, COMPANY, USER, {"day_id": str(day_id(index)), "expected_raw_sha256": SHA, **scenario.input_})
    assert outcome["ok"], (scenario.name, outcome)
    assert (await row(session, "journal_entries", UUID(entries[0])))["status"] == "posted", scenario.name
    assert str((await row(session, "pos_sales_days", day_id(index)))["journal_entry_id"]) == entries[0], scenario.name
    draft_calls = [as_recorded(record_engine_call(call)) for call in drafts]
    out.append(
      {
        "name": scenario.name,
        "createDraftEntry": draft_calls,
        "commitEntry": [as_recorded(record_engine_call(call)) for call in commits],
        "events": await events_of(session, [link["id"] for call in draft_calls for link in event_links_of(call)]),
        "eventInserts": len(inserts),
      }
    )
  await run.rollback()
  return out


def calls(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{key: run[key] for key in ("name", "createDraftEntry", "commitEntry")} for run in runs]


class TestBookPosSalesDayEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session)
    assert calls(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [run["eventInserts"] for run in runs] == [0] * len(SCENARIOS)

  async def test_with_posting_events_shadow_drafts_with_the_same_arguments_plus_only_the_link_and_commits_as_before(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session)
    for run, before in zip(shadow, off, strict=True):
      name = run["name"]
      [draft], [draft_before] = run["createDraftEntry"], before["createDraftEntry"]
      assert (draft_before[0], draft[0]) == (4, 5), name
      assert draft[1:5] == draft_before[1:5], name
      [event] = run["events"]
      assert UUID_RE.match(event["id"]), name
      assert draft[5] == {"businessEvent": {"id": event["id"], "role": "produced", "onFailure": "log"}}, name
      assert run["commitEntry"] == before["commitEntry"], name
      assert run["eventInserts"] == 1, name

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_calls(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(session, refuse_event=True)
    assert calls(refused) == calls(off)
    assert [(run["events"], run["eventInserts"]) for run in refused] == [([], 1)] * len(SCENARIOS)

  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    card, mixed, _ = [run["events"][0] for run in await run_scenarios(session)]
    matches(
      card,
      {
        "kind": "sale.pos_daily_takings",
        "category": "income.sales",
        "occurred_on": "2026-09-30",
        "subject_type": None,
        "party_type": None,
        "currency": "SEK",
        "amount": 112,
        "amount_sek": 112,
        "tax_amounts": [{"tax": "vat", "treatment": None, "amount_sek": 12}],
        "evidence": {"direction": "in", "link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.pos-daily-takings@", card["mapping_version"])
    matches(mixed, {"occurred_on": "2026-10-01", "amount": 1027.5, "tax_amounts": [{"tax": "vat", "amount_sek": 127.5}]})
