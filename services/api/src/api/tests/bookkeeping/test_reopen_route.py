"""Ports of the reopen route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/fiscal-periods/[id]/reopen/__tests__/route.test.ts (11): the service replaced as in the TS
- src/app/api/bookkeeping/fiscal-periods/[id]/reopen/__tests__/route.engine-input.test.ts (5): what the reopen hands the
  engine, call by call, against Accounted's committed fixture (fixtures/reopen_route.engine-input.json, copied verbatim)

Four of the engine-input cases run with POSTING_EVENTS=shadow or strict.
"""

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent
from api.bookkeeping import engine
from api.bookkeeping import fiscal_year_reopen as service
from api.bookkeeping.fiscal_year_reopen import FiscalYearReopenEligibilityOutcome, FiscalYearReopenOutcome
from api.bookkeeping.service import BookkeepingDatabaseError, EntryAlreadyReversedError
from api.common import fiscal_year_reopen as rpc
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period, refuse_writes
from api.tests.fixtures.engine_input import event_links_of, left_out, record_engine_call, without_event_links
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERIOD_1 = "967b285e-2dcb-5661-91f6-68a799845858"
URL = f"/bookkeeping/fiscal-periods/{PERIOD_1}/reopen"
BODY = {"confirm_name": "2025", "confirm_annual_report_not_adopted": True}
ELIGIBILITY = {
  "eligible": True,
  "blockers": [],
  "resume": False,
  "period": {"id": PERIOD_1, "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31", "closing_entry_id": "je-1"},
  "next_period": {"id": "period-2", "name": "2026"},
  "entries": [],
  "annual_report": {"versions_to_supersede": 1, "pending_signatures": 1, "agm_date": None},
  "registry": {"fetched_at": "2026-10-18T00:00:00Z", "reports": 0},
}


def eligibility_answers(monkeypatch: pytest.MonkeyPatch, *outcomes: FiscalYearReopenEligibilityOutcome) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, service, "get_fiscal_year_reopen_eligibility", *outcomes)


def reopen_answers(monkeypatch: pytest.MonkeyPatch, *outcomes: FiscalYearReopenOutcome) -> list[tuple[Any, ...]]:
  return answers(monkeypatch, service, "reopen_closed_fiscal_year", *outcomes)


class TestPreview:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = eligibility_answers(monkeypatch)
    assert (await anonymous(app, "GET", URL)).status_code == 401
    assert calls == []

  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_the_service_reads_or_reopens(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = [eligibility_answers(monkeypatch), reopen_answers(monkeypatch), answers(monkeypatch, agent, "ensure_tic_snapshot")]
    for res in (await client.get("/bookkeeping/fiscal-periods/new/reopen"), await client.post("/bookkeeping/fiscal-periods/new/reopen", json=BODY)):
      assert res.status_code == 404
      assert error_code(res) == "FISCAL_YEAR_REOPEN_NOT_FOUND"
    assert calls == [[], [], []]

  async def test_returns_the_preview(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = eligibility_answers(monkeypatch, FiscalYearReopenEligibilityOutcome(ok=True, eligibility=ELIGIBILITY))
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.json()["data"] == ELIGIBILITY
    assert [call[:3] for call in calls] == [(company, PERIOD_1, user.id)]

  async def test_hands_the_service_a_registry_refresh_that_re_fetches_tic_for_the_gates_keys(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = eligibility_answers(monkeypatch, FiscalYearReopenEligibilityOutcome(ok=True, eligibility=ELIGIBILITY))
    refreshed = answers(monkeypatch, agent, "ensure_tic_snapshot")
    await client.get(URL)
    await calls[0][3]()
    assert refreshed == [(user.id, company, {"timeout_ms": 10_000, "require_keys": ("financialReports", "financialReportsComplete"), "purpose": "refresh"})]

  @pytest.mark.parametrize(
    ("code", "status"), [("FISCAL_YEAR_REOPEN_NOT_FOUND", 404), ("FISCAL_YEAR_REOPEN_FORBIDDEN", 403), ("FISCAL_YEAR_REOPEN_FAILED", 500)]
  )
  async def test_returns_404_and_403_from_the_service_codes(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, code: str, status: int
  ) -> None:
    eligibility_answers(monkeypatch, FiscalYearReopenEligibilityOutcome(ok=False, code=code))
    res = await client.get(URL)
    assert res.status_code == status
    assert error_code(res) == code


class TestExecute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = reopen_answers(monkeypatch)
    assert (await anonymous(app, "POST", URL, json=BODY)).status_code == 401
    assert calls == []

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, viewer_company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = reopen_answers(monkeypatch)
    assert (await client.post(URL, json=BODY)).status_code == 403
    assert calls == []

  @pytest.mark.parametrize(
    "body",
    [{"confirm_annual_report_not_adopted": True}, {"confirm_name": "2025"}, {"confirm_name": "2025", "confirm_annual_report_not_adopted": "yes"}],
  )
  async def test_returns_400_without_the_year_name_or_the_statement(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
  ) -> None:
    calls = reopen_answers(monkeypatch)
    assert (await client.post(URL, json=body)).status_code == 400
    assert calls == []

  async def test_reopens_and_answers_what_was_reversed(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"id": "je-1", "kind": "closing_entry", "voucher_series": "A", "voucher_number": 43, "entry_date": "2025-12-31", "fiscal_period_id": PERIOD_1}
    calls = reopen_answers(monkeypatch, FiscalYearReopenOutcome(ok=True, period_name="2025", reversed=[entry], superseded_versions=1))
    res = await client.post(URL, json=BODY)
    assert res.status_code == 200
    assert res.json()["data"] == {
      "periodName": "2025",
      "resumed": False,
      "reversed": [{"id": "je-1", "kind": "closing_entry", "voucher": "A43"}],
      "supersededVersions": 1,
    }
    [(company_id, period_id, user_id, options)] = calls
    assert (company_id, period_id, user_id) == (company, PERIOD_1, user.id)
    assert (options["confirm_name"], options["confirm_not_adopted"]) == ("2025", True)
    assert callable(options["refresh_registry"])

  async def test_returns_409_with_the_blockers_when_the_year_is_ineligible(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    blockers = [{"code": "annual_report_registered"}]
    reopen_answers(monkeypatch, FiscalYearReopenOutcome(ok=False, code="FISCAL_YEAR_REOPEN_INELIGIBLE", blockers=blockers))
    res = await client.post(URL, json=BODY)
    assert res.status_code == 409
    assert error_code(res) == "FISCAL_YEAR_REOPEN_INELIGIBLE"
    assert res.json()["error"]["details"]["blockers"] == blockers

  @pytest.mark.parametrize(
    ("code", "status"),
    [
      ("FISCAL_YEAR_REOPEN_CONFIRMATION_REQUIRED", 400),
      ("FISCAL_YEAR_REOPEN_CONFIRMATION_MISMATCH", 400),
      ("FISCAL_YEAR_REOPEN_FORBIDDEN", 403),
      ("FISCAL_YEAR_REOPEN_INCOMPLETE", 500),
    ],
  )
  async def test_maps_the_confirmation_forbidden_and_incomplete_refusals(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, code: str, status: int
  ) -> None:
    reopen_answers(monkeypatch, FiscalYearReopenOutcome(ok=False, code=code, stopped_at="A43" if code.endswith("INCOMPLETE") else None))
    res = await client.post(URL, json=BODY)
    assert res.status_code == status
    assert error_code(res) == code


# ── the engine input ─────────────────────────────────────────────────────────────────────────────────────────────────

FIXTURE = Path(__file__).parent / "fixtures" / "reopen_route.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
CLOSED = "00000000-0000-4000-8000-00000000f025"
NEXT = "00000000-0000-4000-8000-00000000f026"


def entry(kind: str, n: int) -> dict[str, Any]:
  in_next_year = kind in ("result_appropriation", "opening_balance")
  return {
    "id": f"00000000-0000-4000-8000-0000000e00{n:02d}",
    "kind": kind,
    "voucher_series": "A",
    "voucher_number": n,
    "entry_date": "2026-01-01" if in_next_year else "2025-12-31",
    "fiscal_period_id": NEXT if in_next_year else CLOSED,
  }


# How the engine answers the storno of each entry, by index: posted unless named.
SCENARIOS: list[tuple[str, list[dict[str, Any]], dict[int, str] | None]] = [
  (
    "a closed year reopened: omföring, IB, closing entry and revaluation reversed",
    [entry("result_appropriation", 2), entry("opening_balance", 1), entry("closing_entry", 41), entry("currency_revaluation", 40)],
    None,
  ),
  ("a resumed reopen: the IB was reversed by the run that stopped", [entry("opening_balance", 1), entry("closing_entry", 41)], {0: "already"}),
  (
    "the engine refuses the closing entry storno: the reopen stops, resumable",
    [entry("result_appropriation", 2), entry("closing_entry", 41), entry("currency_revaluation", 40)],
    {1: "refused"},
  ),
]


async def run_scenarios(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[dict[str, Any]], UUID]:
  """Each scenario through the route, with the database's half answered as the TS mocked it and the engine recording."""
  period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
  out = []
  for name, entries, answer in SCENARIOS:
    calls: list[list[Any]] = []

    async def reverse(*args: Any, calls: list[list[Any]] = calls, answer: dict[int, str] | None = answer) -> dict[str, Any]:
      calls.append(record_engine_call(left_out(args)))
      match (answer or {}).get(len(calls) - 1):
        case "already":
          raise EntryAlreadyReversedError
        case "refused":
          raise BookkeepingDatabaseError("post_reversal_entry", "refused")
      return {"id": f"storno-{args[3]}", "status": "posted"}

    monkeypatch.setattr(engine, "reverse_entry", reverse)
    answers(monkeypatch, rpc, "get_fiscal_year_reopen_eligibility", {"ok": True, "eligible": True, "blockers": []})
    closing = next((e["id"] for e in entries if e["kind"] == "closing_entry"), None)
    result = {
      "ok": True,
      "period_name": "2025",
      "resumed": answer is not None,
      "entries": entries,
      "closing_entry_id": closing,
      "superseded_version_ids": [],
    }
    answers(monkeypatch, rpc, "reopen_closed_fiscal_year", result)
    res = await client.post(f"/bookkeeping/fiscal-periods/{period}/reopen", json=BODY)
    recorded = json.loads(json.dumps(calls, default=str).replace(str(company), COMPANY).replace(str(user.id), USER))
    body = res.json()
    outcome = {"status": res.status_code, "body": body["data"] if "data" in body else {"error": body["error"]["code"]}}
    out.append({"name": name, "reversals": recorded, "outcome": outcome})
  return out, period


async def events(session: AsyncSession, period: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM business_events WHERE subject_id = :p"), {"p": period})
  return [dict(r) for r in rows.mappings()]


def refused_links(runs: list[dict[str, Any]]) -> set[str]:
  """The event links of the storno calls the engine answered with an error."""
  return {link["id"] for run, (_, _, answer) in zip(runs, SCENARIOS, strict=True) for index in answer or {} for link in event_links_of(run["reversals"][index])}


class TestReopenEngineInput:
  async def test_hands_the_engine_exactly_what_it_got_before_the_port(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    runs, period = await run_scenarios(client, session, user, company, monkeypatch)
    assert runs == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert await events(session, period) == []

  async def test_with_posting_events_shadow_reverses_with_the_same_calls_plus_only_one_event_link_per_storno(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs, period = await run_scenarios(client, session, user, company, monkeypatch)
    off = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [{**r, "reversals": [without_event_links(c) for c in r["reversals"]]} for r in runs] == off
    links = [link for r in runs for c in r["reversals"] for link in event_links_of(c)]
    assert {(link["role"], link["onFailure"]) for link in links} == {("reversal", "log")}
    # A storno the engine refuses takes its event with it: the savepoint holds both (the TS kept the event).
    assert len({link["id"] for link in links}) == len(links)
    assert {str(e["id"]) for e in await events(session, period)} == {link["id"] for link in links} - refused_links(runs)
    assert len(links) == sum(len(r["reversals"]) for r in runs)

  async def test_with_posting_events_shadow_a_refused_event_write_still_reverses_with_exactly_the_off_calls(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs, _ = await run_scenarios(client, session, user, company, monkeypatch)
    assert runs == json.loads(FIXTURE.read_text(encoding="utf-8"))

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_reopen_before_its_first_storno(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    runs, _ = await run_scenarios(client, session, user, company, monkeypatch)
    for run in runs:
      assert run["reversals"] == [], run["name"]
      assert run["outcome"] == {"status": 500, "body": {"error": "FISCAL_YEAR_REOPEN_INCOMPLETE"}}

  async def test_records_each_storno_as_ledger_storno_of_the_year_reopened_the_owners_own_act(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs, period = await run_scenarios(client, session, user, company, monkeypatch)
    recorded = await events(session, period)
    assert len(recorded) == sum(len(r["reversals"]) for r in runs) - len(refused_links(runs))
    for business_event in recorded:
      assert (business_event["kind"], business_event["subject_type"], business_event["actor_type"]) == ("ledger.storno", "fiscal_period", "user")
      assert (business_event["category"], business_event["amount"], business_event["mapping_version"]) == (None, None, None)
      assert business_event["evidence"] == {"link_basis": "user_created"}
      assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(business_event["occurred_on"]))
