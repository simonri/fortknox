"""Port of src/app/api/bookkeeping/fiscal-periods/[id]/bokslutsdispositioner/__tests__/route.engine-input.test.ts (4).

Posting port, step 2g: what POST bokslutsdispositioner hands the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/bokslutsdispositioner_route.engine-input.json, copied verbatim), which was taken
before the route went through the port. Every argument of create_journal_entry is recorded, so an extra argument, a
changed input or a changed order of the dispositions fails here. The calculators are mocked with fixed proposals as the
TS mocked them (the builder's per-kind functions, the särskild löneskatt and the överavskrivningar calculators);
proposeOveravskrivningar, which the TS ran for real, is its TS body while closing's stub still raises PortStub. The
period is a real row of an aktiebolag; the ids recorded are mapped to the fixture's.

The TS's other three cases run the scenarios with POSTING_EVENTS=shadow (the event link, a refused event write, the
business terms of each event).
"""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent.commit_scope import run_in_operation_commit
from api.bookkeeping import engine
from api.closing import service as closing
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import insert_period, refuse_writes
from api.tests.bookkeeping.test_accruals_route_engine_input import BUSINESS_TERMS, events_of
from api.tests.bookkeeping.test_dispositioner_routes import propose_overavskrivningar
from api.tests.fixtures.engine_input import event_links_of, left_out, record_engine_call, without_event_links
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "bokslutsdispositioner_route.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def proposal(kind: str, label: str, amount: int, debit: str, credit: str) -> dict[str, Any]:
  return {
    "kind": kind,
    "label": label,
    "description": label,
    "amount": amount,
    "lines": [
      {"account_number": debit, "debit_amount": amount, "credit_amount": 0, "line_description": label},
      {"account_number": credit, "debit_amount": 0, "credit_amount": amount, "line_description": label},
    ],
    "warnings": [],
  }


BOLAGSSKATT = proposal("bolagsskatt", "Bolagsskatt 20,6 %", 12515, "8910", "2512")
AVSATTNING = proposal("periodiseringsfond_avsattning", "Avsättning till periodiseringsfond 2025", 20250, "8811", "2125")
ATERFORING_2019 = proposal("periodiseringsfond_ateforing", "Återföring periodiseringsfond 2019", 8000, "2129", "8819")
ATERFORING_2020 = proposal("periodiseringsfond_ateforing", "Återföring periodiseringsfond 2020", 4500, "2120", "8819")
SLP = proposal("sarskild_loneskatt", "Särskild löneskatt på pensionskostnader", 2426, "7533", "2514")

SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "bolagsskatt and an avsättning sent in that order: booked avsättning first, bolagsskatt last",
    "items": [{"kind": "bolagsskatt"}, {"kind": "periodiseringsfond_avsattning", "desiredAmount": 20250}],
  },
  {
    "name": "two fonder returned in one verifikat, an överavskrivning and the särskild löneskatt",
    "items": [
      {"kind": "sarskild_loneskatt"},
      {"kind": "overavskrivningar", "additionalAmount": 8000},
      {"kind": "periodiseringsfond_ateforing", "returns": {"2019": 8000, "2020": 4500}},
    ],
  },
]


@pytest.fixture
def calculators(monkeypatch: pytest.MonkeyPatch) -> None:
  async def load_disposition_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {"bookedTax": 0}

  async def sarskild_loneskatt(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return SLP

  async def overavskrivningar(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {
      "status": "ready",
      "proposal": {
        **proposal("overavskrivningar", "Överavskrivningar", 10000, "8853", "2153"),
        "signedAmount": 10000,
        "computation": {"method": "30-rule"},
      },
      "warning": None,
      "currentReserve": 0,
      "currentPeriodChange": 0,
      "targetReserve": 10000,
      "maximumSignedChange": 10000,
    }

  monkeypatch.setattr(closing, "load_disposition_state", load_disposition_state)
  monkeypatch.setattr(closing, "ateforing_dispositions", lambda *a, **k: {"proposals": [ATERFORING_2019, ATERFORING_2020], "schablonintaktAmount": 0})
  monkeypatch.setattr(closing, "avsattning_disposition", lambda *a, **k: AVSATTNING)
  monkeypatch.setattr(closing, "bolagsskatt_disposition", lambda *a, **k: BOLAGSSKATT)
  monkeypatch.setattr(closing, "fond_uppraekning", lambda *a, **k: {"amount": 0, "reversed": 0, "rows": [], "warnings": []})
  monkeypatch.setattr(closing, "calculate_sarskild_loneskatt", sarskild_loneskatt)
  monkeypatch.setattr(closing, "calculate_overavskrivningar", overavskrivningar)
  fake_while_stubbed(monkeypatch, closing, "propose_overavskrivningar", propose_overavskrivningar, {"additionalAmount": 0})


def _number(value: Any) -> Any:
  """A Decimal amount as the JS number JSON records."""
  if isinstance(value, Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  return str(value)


def _as_recorded(value: Any, ids: dict[str, str]) -> Any:
  """The call as JSON records it, with this run's company, user and period ids as the fixture's."""
  text = json.dumps(value, default=_number, ensure_ascii=False)
  for real, recorded in ids.items():
    text = text.replace(real, recorded)
  return json.loads(text)


async def run_scenarios(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch, *, period: UUID | None = None
) -> list[dict[str, Any]]:
  period = period or await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
  ids = {str(company): COMPANY, str(user.id): USER, str(period): PERIOD}
  out: list[dict[str, Any]] = []
  for scenario in SCENARIOS:
    calls: list[list[Any]] = []

    async def create(*args: Any, calls: list[list[Any]] = calls) -> dict[str, Any]:
      calls.append(record_engine_call(left_out(args)))
      n = len(calls)
      return {"id": f"je-{n}", "voucher_series": "A", "voucher_number": n, "entry_date": args[3]["entry_date"]}

    monkeypatch.setattr(engine, "create_journal_entry", create)
    res = await client.post(f"/bookkeeping/fiscal-periods/{period}/bokslutsdispositioner", json={"items": scenario["items"]})
    assert res.status_code == 200, f"{scenario['name']}: {res.text}"
    out.append({"name": scenario["name"], "createJournalEntry": _as_recorded(calls, ids)})
  return out


class TestBokslutsdispositionerEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    recorded = await run_scenarios(client, session, user, company, monkeypatch)
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(client, session, user, company, monkeypatch)
    off = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for run, off_run in zip(shadow, off, strict=True):
      assert len(run["createJournalEntry"]) == len(off_run["createJournalEntry"]), run["name"]
      links: list[str] = []
      for j, call in enumerate(run["createJournalEntry"]):
        assert without_event_links(call) == off_run["createJournalEntry"][j], f"{run['name']} #{j}"
        [link] = event_links_of(call)
        assert UUID_RE.match(link["id"]), f"{run['name']} #{j}"
        assert {k: v for k, v in link.items() if k != "id"} == {"role": "produced", "onFailure": "log"}
        links.append(link["id"])
      assert [e["id"] for e in await events_of(session, links)] == links, run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS refused the business_events insert (42501) and also counted one attempted event write per verifikat; the
    # database refuses it here, so the attempts are not counted.
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    refused = await run_scenarios(client, session, user, company, monkeypatch)
    assert [run["createJournalEntry"] for run in refused] == [run["createJournalEntry"] for run in json.loads(FIXTURE.read_text(encoding="utf-8"))]

  async def test_records_what_happened_in_business_terms(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, calculators: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
    runs = await run_scenarios(client, session, user, company, monkeypatch, period=period)
    events = [await events_of(session, [link["id"] for call in run["createJournalEntry"] for link in event_links_of(call)]) for run in runs]
    avsattning, bolagsskatt = events[0]
    assert {k: avsattning[k] for k in BUSINESS_TERMS} == {
      "kind": "year_end.closing",
      "category": "se.closing.appropriations",
      "occurred_on": "2025-12-31",
      "subject_type": "fiscal_period",
      "subject_id": str(period),
      "party_type": None,
      "currency": "SEK",
      "amount": 20250,
      "amount_sek": 20250,
      "tax_amounts": [],
      "evidence": {"link_basis": "user_created"},
      "pending_operation_id": None,
      "jurisdiction": "SE",
    }
    assert avsattning["mapping_version"].startswith("se.year-end-dispositions@")
    assert (bolagsskatt["category"], bolagsskatt["amount"]) == ("se.closing.appropriations", 12515)
    # Two fonder returned in one verifikat, the överavskrivning, then the särskild löneskatt (a personnel cost).
    assert [(e["category"], e["amount"]) for e in events[1]] == [
      ("se.closing.appropriations", 12500),
      ("se.closing.appropriations", 8000),
      ("expense.personnel", 2426),
    ]

  @pytest.mark.needs_stub("api.agent.commit_scope.run_in_operation_commit")
  async def test_inside_an_approval_the_event_names_the_operation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
    operation = "00000000-0000-4000-8000-0000000c0001"
    staged = await run_in_operation_commit(operation, lambda: run_scenarios(client, session, user, company, monkeypatch, period=period))
    [first] = await events_of(session, [event_links_of(staged[0]["createJournalEntry"][0])[0]["id"]])
    assert first["evidence"]["link_basis"] == "agent_proposed_user_approved"
    assert first["evidence"]["link_evidence"] == {"pending_operation_id": operation}
    assert first["pending_operation_id"] == operation
