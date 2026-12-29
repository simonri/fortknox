"""Port of src/lib/webshop-orders/__tests__/book-order.engine-input.test.ts (4 cases).

Posting port, step 2: what book_order_through_engine hands the engine, recorded call by call and compared with Accounted's
committed fixture (fixtures/book_order.engine-input.json, copied verbatim), taken before the producer went through the port.
The order is booked draft -> claim -> commit, so both engine calls are recorded.

The TS faked the engine's answers. Here the recorded engine runs: every scenario's order is a real row and is really booked,
and each run is rolled back so the next one books the same orders again. Only the orderunderlag's PDF is left out."""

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
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import UUID_RE, as_recorded, events_of, matches
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call, seed_recorded_company
from api.tests.ledger.conftest import insert_account
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import order_underlag
from api.webshop_orders.book_order import book_order_through_engine, load_webshop_order
from api.webshop_orders.booking_lines import build_order_booking_lines, default_entry_date, order_booking_description
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "book_order.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"


def order_id(index: int) -> UUID:
  return UUID(f"00000000-0000-4000-8000-{index + 1:012d}")


@dataclass
class Scenario:
  name: str
  order: dict[str, Any] = field(default_factory=dict)
  extra: dict[str, Any] = field(default_factory=dict)


SCENARIOS = [
  Scenario("paid order in SEK at 25 % moms"),
  Scenario(
    "refund row of an order",
    {
      "row_type": "refund",
      "parent_order_id": order_id(0),
      "external_id": "woo_butik.example.se_refund_9001",
      "order_date": date(2026, 8, 5),
      "paid_date": None,
      "total": -125,
      "total_tax": -25,
      "total_sek": -125,
      "vat_breakdown": [{"rate": 25, "net": 100, "tax": 25}],
    },
  ),
  Scenario(
    "order in euro with a resolved SEK total, two rates",
    {
      "currency": "EUR",
      "order_date": date(2026, 8, 10),
      "paid_date": date(2026, 8, 11),
      "total": 61.2,
      "total_tax": 9,
      "total_sek": 688.5,
      "exchange_rate": 11.25,
      "vat_breakdown": [{"rate": 25, "net": 40, "tax": 10}, {"rate": 12, "net": 10, "tax": 1.2}],
      "customer_country": "DE",
    },
  ),
  Scenario(
    "order with its own verifikationsserie and a note",
    {"order_date": date(2026, 8, 12), "paid_date": date(2026, 8, 12), "payment_method": "stripe", "payment_method_title": "Kort"},
    {"voucher_series": "W", "notes": "Underlag: orderunderlag från butiken."},
  ),
]


@pytest.fixture(autouse=True)
def _no_underlag(monkeypatch: pytest.MonkeyPatch) -> None:
  async def archived(*_: Any, **__: Any) -> Any:
    return order_underlag.ArchiveOrderUnderlagResult(ok=True, document_id=None)

  monkeypatch.setattr(order_underlag, "archive_webshop_order_underlag", archived)


@pytest_asyncio.fixture(autouse=True)
async def _books(session: AsyncSession) -> None:
  """The recorded company with an open 2026, the sales accounts and every scenario's order. 1686 is left to the producer."""
  await seed_recorded_company(session, COMPANY, USER)
  company, user = UUID(COMPANY), UUID(USER)
  await insert(
    session,
    "fiscal_periods",
    id=UUID(PERIOD),
    user_id=user,
    company_id=company,
    name="2026",
    period_start=date(2026, 1, 1),
    period_end=date(2026, 12, 31),
  )
  for account in ("3001", "3002", "2611", "2621"):
    await insert_account(session, company, user, account)
  for index, scenario in enumerate(SCENARIOS):
    number = str(1001 + index)
    values = {"external_id": f"woo_butik.example.se_order_{number}", "customer_country": "SE", "line_items": [], **scenario.order}
    await insert_order(session, company, User(id=user), id=order_id(index), platform_order_id=number, order_number=number, **values)


def recorded_input(input_: dict[str, Any]) -> dict[str, Any]:
  """The TS leaves an unset series or note undefined, which JSON drops; here it is None."""
  return {key: value for key, value in input_.items() if not (key in ("voucher_series", "notes") and value is None)}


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
      _drafts.append([*args[:3], recorded_input(args[3]), *args[4:]])
      entry = await real_draft(*args)
      _entries.append(str(entry["id"]))
      return entry

    async def commit_entry(*args: Any, _commits: list[list[Any]] = commits, _entries: list[str] = entries, _index: int = index) -> Any:
      _commits.append([*args[:3], f"je-{_index}" if [args[3]] == _entries else args[3], *args[4:]])
      return await real_commit(*args)

    order = await load_webshop_order(session, COMPANY, str(order_id(index)))
    assert order is not None
    input_ = {
      "fiscal_period_id": PERIOD,
      "entry_date": default_entry_date(order),
      "description": order_booking_description(order),
      "lines": build_order_booking_lines(order=order),
      **scenario.extra,
    }
    with pytest.MonkeyPatch.context() as patch, event_inserts((await session.connection()).sync_connection) as inserts:
      patch.setattr(engine, "create_draft_entry", create_draft_entry)
      patch.setattr(engine, "commit_entry", commit_entry)
      outcome = await book_order_through_engine(session, COMPANY, USER, order, input_)
    assert outcome["ok"], (scenario.name, outcome)
    assert (await row(session, "journal_entries", UUID(entries[0])))["status"] == "posted", scenario.name
    assert str((await row(session, "webshop_orders", order_id(index)))["journal_entry_id"]) == entries[0], scenario.name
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


class TestBookOrderThroughEngineEngineInput:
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
    paid, refund, euro, _ = [run["events"][0] for run in await run_scenarios(session)]
    matches(
      paid,
      {
        "kind": "sale.webshop_order",
        "category": "income.sales",
        "occurred_on": "2026-08-01",
        "subject_type": None,
        "party_type": None,
        "currency": "SEK",
        "amount": 500,
        "amount_sek": 500,
        "tax_amounts": [{"tax": "vat", "treatment": None, "amount_sek": 100}],
        "evidence": {"direction": "in", "link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.webshop-order-lines@", paid["mapping_version"])
    # A refund is the same kind, money going out: magnitudes, the direction says which way.
    matches(
      refund,
      {
        "occurred_on": "2026-08-05",
        "amount": 125,
        "amount_sek": 125,
        "tax_amounts": [{"tax": "vat", "amount_sek": 25}],
        "evidence": {"direction": "out"},
      },
    )
    matches(
      euro,
      {"occurred_on": "2026-08-11", "currency": "EUR", "amount": 61.2, "amount_sek": 688.5, "tax_amounts": [{"tax": "vat", "amount_sek": 101.25}]},
    )
