"""Port of src/lib/skatteverket/__tests__/skattekonto-account-service.engine-input.test.ts: what the transfer draft hands the engine,
against the fixture Accounted recorded before its producer went through the posting port, and the event the port records of it while
POSTING_EVENTS is on. The engine really drafts; its calls are recorded on the way, the ids as the fixture names them."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping import engine
from api.settings import settings
from api.skatteverket.skattekonto_account_service import create_skattekonto_transfer_draft, set_skattekonto_account
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.posting_port_doubles import events_of
from api.tests.fixtures.engine_input import event_inserts, event_links_of, record_engine_call, without_event_links
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks

pytestmark = pytest.mark.asyncio

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures" / "skattekonto-account-service.engine-input.json").read_text(), parse_float=Decimal)
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
FISCAL_PERIOD = "00000000-0000-4000-8000-00000000f001"
UUID_TEXT = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

# Per fixture scenario: the account the company runs now, and the verifikat that leaves a balance on the other.
SCENARIOS = [
  ("2012", (("1630", 800, 0), ("1930", 0, 800)), "2026-09-01"),
  ("1630", (("1930", "1234.5", 0), ("2012", 0, "1234.5")), "2026-10-14"),
]


@dataclass
class Run:
  name: str
  drafts: list[list[Any]]
  events: list[dict[str, Any]]
  attempts: int

  @property
  def recorded(self) -> dict[str, Any]:
    return {"name": self.name, "createDraftEntry": self.drafts}


type Scenarios = Callable[[], Awaitable[list[Run]]]


@pytest_asyncio.fixture
async def scenarios(books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> Scenarios:
  await books.become("enskild_firma")
  ctx = LedgerOperationContext(books.session, books.seeded.company_id, structlog.get_logger("test"), books.seeded.user_id)
  for account in ("2012", "1630"):  # Both in the chart.
    assert (await set_skattekonto_account(ctx, account)).ok
  names = {str(books.seeded.company_id): COMPANY, str(books.seeded.user_id): USER, str(books.seeded.fiscal_period_id): FISCAL_PERIOD}
  create_draft_entry = engine.create_draft_entry

  def as_fixture(value: Any) -> Any:
    if isinstance(value, dict):
      return {key: as_fixture(item) for key, item in value.items()}
    return [as_fixture(item) for item in value] if isinstance(value, list) else names.get(str(value), value)

  async def run(name: str, now: str, lines: Any, day: str) -> Run:
    drafts: list[list[Any]] = []

    async def drafting(*args: Any) -> Any:
      drafts.append(as_fixture(record_engine_call(list(args))))
      return await create_draft_entry(*args)

    monkeypatch.setattr(engine, "create_draft_entry", drafting)
    async with books.session.begin_nested() as savepoint:
      await books.settings(skattekonto_account=now)
      await books.verifikat(*lines)
      with event_inserts((await books.session.connection()).sync_connection) as attempts:
        outcome = await create_skattekonto_transfer_draft(ctx, entry_date=day)
      assert outcome.ok, outcome
      events = await events_of(books.session, books.seeded.company_id)
      await savepoint.rollback()
    return Run(name, drafts, events, len(attempts))

  async def run_all() -> list[Run]:
    return [await run(recorded["name"], *scenario) for recorded, scenario in zip(FIXTURE, SCENARIOS, strict=True)]

  return run_all


async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "")
  runs = await scenarios()
  assert [run.recorded for run in runs] == FIXTURE
  assert [run.attempts for run in runs] == [0, 0]


async def test_shadow_drafts_with_only_the_link_added(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  for run, before in zip(await scenarios(), FIXTURE, strict=True):
    [call], [event] = run.drafts, run.events
    assert call[0] == 5
    assert [without_event_links(call)] == before["createDraftEntry"]
    assert event_links_of(call) == [{"id": event["id"], "role": "produced", "onFailure": "log"}]
    assert UUID_TEXT.fullmatch(event["id"])


async def test_shadow_drafts_as_before_when_the_event_is_refused(books: SkattekontoBooks, scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  async with refuse(books.session, "business_events", "INSERT", "business_events refused", "42501"):
    runs = await scenarios()
  assert [run.recorded for run in runs] == FIXTURE
  assert [(run.attempts, run.events) for run in runs] == [(1, []), (1, [])]


async def test_records_what_happened_in_business_terms(scenarios: Scenarios, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
  [[surplus], [debt]] = [run.events for run in await scenarios()]
  assert surplus == {
    **surplus,
    "kind": "ledger.manual",
    "category": "se.tax.settlement",
    "occurred_on": "2026-09-01",
    "subject_type": None,
    "party_type": None,
    "currency": "SEK",
    "amount": 800,
    "amount_sek": 800,
    "evidence": {},
    "pending_operation_id": None,
    "mapping_version": ANY,
    "jurisdiction": "SE",
  }
  assert surplus["mapping_version"].startswith("se.skattekonto-account-transfer@")
  assert (debt["occurred_on"], debt["amount"]) == ("2026-10-14", 1234.5)
