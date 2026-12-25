"""Ports of the year-end route tests:

- src/app/api/bookkeeping/fiscal-periods/[id]/accruals/__tests__/route.test.ts (9)
- src/app/api/bookkeeping/fiscal-periods/[id]/depreciation/__tests__/route.test.ts (10)
- src/app/api/bookkeeping/fiscal-periods/__tests__/bokslut-checklist-route.test.ts (4)

What the TS mocked (closing's proposal builders and depreciation services, getCompanyEntityType, the checklist service,
the engine's createJournalEntry) is replaced with monkeypatch; the closing functions the TS ran for real
(proposeManualAccrued / proposeManualPrepaid) run for real here too.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import engine, year_end_service
from api.closing import service as closing
from api.common.refusal import coded_refusal
from api.companies import context as company_context
from api.models.user import User
from api.tests.assets.pg_assets import insert_asset
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class Calls:
  def __init__(self) -> None:
    self.args: list[tuple[Any, ...]] = []
    self.kwargs: list[dict[str, Any]] = []


def replace(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, returns: Any = None, raises: BaseException | None = None) -> Calls:
  calls = Calls()

  async def run(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(module, name, run)
  return calls


# ── /accruals ────────────────────────────────────────────────────────────────────────────────────────────────


SNAPSHOT = {"notices": [], "fiscalPeriod": {"id": "period-1", "name": "FY 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}, "proposals": []}
ACCRUED = {"kind": "manual_accrued_expense", "amount": 5000, "expense_account": "5010", "accrued_account": "2990", "description": "Hyra december"}


@pytest.fixture
def accruals(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  calls = {
    "build": replace(monkeypatch, closing, "build_accruals_proposal", returns=SNAPSHOT),
    "detect": replace(monkeypatch, closing, "detect_periodisering", returns=[]),
    "entity": replace(monkeypatch, company_context, "get_company_entity_type", returns="aktiebolag"),
    "create": replace(monkeypatch, engine, "create_journal_entry", returns={"id": "je-1"}),
  }
  return calls


class TestAccrualsPreview:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, accruals: dict[str, Calls]) -> None:
    assert (await anonymous(app, "GET", "/bookkeeping/fiscal-periods/period-1/accruals")).status_code == 401

  async def test_returns_the_snapshot_plus_auto_detected_suggestions(
    self, client: httpx.AsyncClient, company: UUID, accruals: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    detect = replace(
      monkeypatch,
      closing,
      "detect_periodisering",
      returns=[{"source_invoice_id": "sup-1", "source_type": "supplier_invoice", "original_amount": 12000, "periodisering_amount": 6000, "confidence": "high"}],
    )
    res = await client.get("/bookkeeping/fiscal-periods/period-1/accruals")
    assert res.status_code == 200
    assert len(res.json()["data"]["autoDetected"]) == 1
    assert detect.args[0][1:] == (company, "period-1")
    assert detect.kwargs[0] == {"entity_type": "aktiebolag"}
    # The signed-in member's wizard lists each employee's figures.
    assert accruals["build"].args[0][1:] == (company, "period-1")
    assert accruals["build"].kwargs[0] == {"employee_detail": True}

  async def test_threads_entity_type_enskild_firma_to_the_detector(
    self, client: httpx.AsyncClient, company: UUID, accruals: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, company_context, "get_company_entity_type", returns="enskild_firma")
    res = await client.get("/bookkeeping/fiscal-periods/period-1/accruals")
    assert res.status_code == 200
    assert accruals["detect"].kwargs[0] == {"entity_type": "enskild_firma"}

  async def test_falls_back_to_null_entity_type_when_the_entity_type_cannot_be_resolved(
    self, client: httpx.AsyncClient, company: UUID, accruals: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, company_context, "get_company_entity_type", returns=None)
    res = await client.get("/bookkeeping/fiscal-periods/period-1/accruals")
    assert res.status_code == 200
    assert accruals["detect"].kwargs[0] == {"entity_type": None}

  async def test_still_returns_the_snapshot_when_auto_detect_throws(
    self, client: httpx.AsyncClient, company: UUID, accruals: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "detect_periodisering", raises=RuntimeError("boom"))
    res = await client.get("/bookkeeping/fiscal-periods/period-1/accruals")
    assert res.status_code == 200
    assert res.json()["data"]["autoDetected"] == []

  async def test_writes_the_proposals_amounts_as_json_numbers(
    self, client: httpx.AsyncClient, company: UUID, accruals: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    proposal = closing.propose_manual_accrued({**ACCRUED, "closing_date": "2025-12-31"})
    replace(monkeypatch, closing, "build_accruals_proposal", returns={**SNAPSHOT, "proposals": [proposal]})
    replace(monkeypatch, closing, "detect_periodisering", returns=[{"original_amount": Decimal("12000.50")}])
    data = (await client.get("/bookkeeping/fiscal-periods/period-1/accruals")).json()["data"]
    assert data["proposals"][0]["amount"] == 5000
    assert [line["debit_amount"] for line in data["proposals"][0]["lines"]] == [5000, 0]
    assert data["autoDetected"] == [{"original_amount": 12000.5}]


async def open_period(session: AsyncSession, user: User) -> UUID:
  company = await make_company(session, user)
  return await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="FY 2025")


class TestAccrualsPost:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, accruals: dict[str, Calls]) -> None:
    assert (await anonymous(app, "POST", "/bookkeeping/fiscal-periods/period-1/accruals", json={"items": [ACCRUED]})).status_code == 401
    assert accruals["create"].args == []

  async def test_rejects_a_malformed_dimensions_bag_with_400_before_anything_is_posted(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, accruals: dict[str, Calls]
  ) -> None:
    period = await open_period(session, user)
    res = await client.post(f"/bookkeeping/fiscal-periods/{period}/accruals", json={"items": [{**ACCRUED, "dimensions": {"projekt": "P001"}}]})
    assert res.status_code == 400
    assert accruals["create"].args == []

  async def test_returns_404_for_a_period_outside_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID, accruals: dict[str, Calls]
  ) -> None:
    foreign_company = await make_company(session, other_user, active=False)
    foreign = await insert_period(session, foreign_company, other_user.id, "2025-01-01", "2025-12-31")
    res = await client.post(f"/bookkeeping/fiscal-periods/{foreign}/accruals", json={"items": [{**ACCRUED, "dimensions": {"6": "P001"}}]})
    assert res.status_code == 404
    assert accruals["create"].args == []

  async def test_tags_the_result_leg_of_a_manual_accrual_with_its_dimensions_and_leaves_the_interim_leg_untagged(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, accruals: dict[str, Calls]
  ) -> None:
    period = await open_period(session, user)
    res = await client.post(
      f"/bookkeeping/fiscal-periods/{period}/accruals",
      json={
        "items": [
          {**ACCRUED, "dimensions": {"1": "KS01", "6": "P001"}},
          {"kind": "manual_prepaid_expense", "amount": 12000, "expense_account": "6310", "prepaid_account": "1730", "description": "Försäkring 2026"},
        ]
      },
    )
    assert res.status_code == 200
    assert len(accruals["create"].args) == 2

    def lines_of(call: int) -> list[tuple[str, Any]]:
      return [(line["account_number"], line.get("dimensions")) for line in accruals["create"].args[call][3]["lines"]]

    assert lines_of(0) == [("5010", {"1": "KS01", "6": "P001"}), ("2990", None)]
    # No bag sent: the proposal's lines post exactly as before.
    assert lines_of(1) == [("1730", None), ("6310", None)]
    first = accruals["create"].args[0][3]
    assert first["description"] == "Periodisering: Upplupen kostnad: Hyra december (vänds 2026-01-01)"
    assert (first["entry_date"], first["source_type"], first["voucher_series"]) == ("2025-12-31", "manual", "A")


# ── /depreciation ────────────────────────────────────────────────────────────────────────────────────────────

ORDINARY = {"fiscalPeriod": {"id": "period-1", "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}, "items": [], "totalAmount": 0}
TAX = {"status": "ready", "method": "rakenskapsenlig", "selectedRule": "huvudregel_30", "openingTaxValue": 100_000, "result": None}


@pytest.fixture
def depreciation(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  return {
    "propose": replace(monkeypatch, closing, "propose_annual_postings", returns=ORDINARY),
    "load": replace(monkeypatch, closing, "load_tax_depreciation_view", returns=TAX),
    "preview": replace(monkeypatch, closing, "preview_tax_depreciation_election", returns=TAX),
    "save": replace(monkeypatch, closing, "save_tax_depreciation_election", returns=TAX),
    "commit": replace(monkeypatch, closing, "commit_annual_postings", returns={"posted": [], "skipped": []}),
  }


RESTVARDE = {"method": "restvarde", "opening_tax_value": 100_000, "elected_deduction": 25_000}


class TestDepreciation:
  async def test_get_returns_401_when_unauthenticated(self, app: FastAPI, depreciation: dict[str, Calls]) -> None:
    assert (await anonymous(app, "GET", "/bookkeeping/fiscal-periods/period-1/depreciation")).status_code == 401

  async def test_returns_ordinary_and_tax_depreciation_for_the_active_company(
    self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls]
  ) -> None:
    res = await client.get("/bookkeeping/fiscal-periods/period-1/depreciation")
    assert res.status_code == 200
    assert res.json()["data"] == {**ORDINARY, "tax": TAX}
    assert depreciation["load"].args[0][1:] == (company, "period-1")

  async def test_returns_a_read_only_tax_preview_for_validated_query_inputs(
    self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls]
  ) -> None:
    res = await client.get(
      "/bookkeeping/fiscal-periods/period-1/depreciation", params={"tax_method": "rakenskapsenlig", "tax_rule": "huvudregel_30", "opening_tax_value": "100000"}
    )
    assert res.status_code == 200
    assert depreciation["preview"].args[0][1:] == (
      company,
      "period-1",
      {"method": "rakenskapsenlig", "selected_rule": "huvudregel_30", "opening_tax_value": 100_000},
    )

  async def test_get_returns_404_when_the_fiscal_period_is_missing(
    self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "load_tax_depreciation_view", raises=ValueError("Fiscal period not found"))
    res = await client.get("/bookkeeping/fiscal-periods/period-1/depreciation")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_put_returns_401_when_unauthenticated(self, app: FastAPI, depreciation: dict[str, Calls]) -> None:
    assert (await anonymous(app, "PUT", "/bookkeeping/fiscal-periods/period-1/depreciation", json=RESTVARDE)).status_code == 401

  async def test_returns_400_for_an_incoherent_method_and_annual_rule(self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls]) -> None:
    res = await client.put(
      "/bookkeeping/fiscal-periods/period-1/depreciation", json={"method": "restvarde", "selected_rule": "huvudregel_30", "elected_deduction": 25_000}
    )
    assert res.status_code == 400
    assert depreciation["save"].args == []

  async def test_put_returns_404_when_the_fiscal_period_is_missing(
    self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "save_tax_depreciation_election", raises=ValueError("Fiscal period not found"))
    res = await client.put("/bookkeeping/fiscal-periods/period-1/depreciation", json=RESTVARDE)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"

  async def test_returns_period_locked_when_the_snapshot_cannot_be_saved(
    self, client: httpx.AsyncClient, company: UUID, depreciation: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "save_tax_depreciation_election", raises=closing.TaxDepreciationPeriodLockedError("Fiscal period is locked"))
    res = await client.put("/bookkeeping/fiscal-periods/period-1/depreciation", json=RESTVARDE)
    assert res.json()["error"]["code"] == "PERIOD_LOCKED"

  async def test_saves_a_validated_annual_election_for_the_active_company(
    self, client: httpx.AsyncClient, user: User, company: UUID, depreciation: dict[str, Calls]
  ) -> None:
    res = await client.put(
      "/bookkeeping/fiscal-periods/period-1/depreciation",
      json={
        "method": "rakenskapsenlig",
        "selected_rule": "kompletteringsregel_20",
        "opening_tax_value": 100_000,
        "elected_deduction": 20_000,
        "book_conformity_confirmed": True,
      },
    )
    assert res.status_code == 200
    assert depreciation["save"].args[0][1:] == (
      company,
      user.id,
      "period-1",
      {
        "method": "rakenskapsenlig",
        "selected_rule": "kompletteringsregel_20",
        "opening_tax_value": 100_000,
        "elected_deduction": 20_000,
        "book_conformity_confirmed": True,
      },
    )

  async def test_post_continues_to_post_ordinary_depreciation_only(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, depreciation: dict[str, Calls]
  ) -> None:
    period = await open_period(session, user)
    assert (await client.post(f"/bookkeeping/fiscal-periods/{period}/depreciation", json={})).status_code == 200
    assert depreciation["commit"].args[0][1:] == (depreciation["commit"].args[0][1], user.id, str(period))
    assert depreciation["commit"].kwargs[0] == {"asset_ids": None}

  async def test_answers_with_the_proposal_and_with_what_was_posted(
    self, client: httpx.AsyncClient, company: UUID, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_engine_owner_stubs(monkeypatch)
    user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company})).scalar_one()
    period = await insert_fiscal_period(session, user_id, company)
    await insert_accounts(session, company, user_id, "7832", "1229")
    asset = await insert_asset(session, Seeded(user_id, company, period))
    replace(monkeypatch, closing, "load_tax_depreciation_view", returns=TAX)
    shown = await client.get(f"/bookkeeping/fiscal-periods/{period}/depreciation")
    assert shown.status_code == 200, shown.text
    assert (shown.json()["data"]["totalAmount"], shown.json()["data"]["items"][0]["asset"]["acquisition_cost"]) == (20_000, 100_000)
    res = await client.post(f"/bookkeeping/fiscal-periods/{period}/depreciation", json={"asset_ids": [str(asset)]})
    assert res.status_code == 200, res.text
    (line,) = res.json()["data"]["posted"]
    assert (line["assetId"], line["entry"]["status"], res.json()["data"]["skipped"]) == (str(asset), "posted", [])


# ── /bokslut-checklist ───────────────────────────────────────────────────────────────────────────────────────

# Route path ids are uuids: the route answers its 404 to anything else before it reads.
FY_2026 = "bb30235f-5bff-5126-9d29-5a67a835bccb"
NOPE_ID = "de4ba771-91d4-59ed-8f99-a25a38e6dbeb"
CHECKLIST_URL = f"/bookkeeping/fiscal-periods/{FY_2026}/bokslut-checklist"

CHECKLIST = {
  "period": {"id": FY_2026, "name": "Räkenskapsår 2026", "period_start": "2026-01-01", "period_end": "2026-12-31"},
  "items": [],
  "summary": {"total": 0, "done": 0, "not_applicable": 0, "open": 0},
}


@pytest.fixture
def checklist(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  return {
    "build": replace(monkeypatch, closing, "build_bokslut_checklist", returns=CHECKLIST),
    "set": replace(monkeypatch, closing, "set_checklist_item", returns={"item_key": "inventory_valued", "state": "done"}),
  }


class TestBokslutChecklist:
  async def test_401_without_a_session(self, app: FastAPI, checklist: dict[str, Calls]) -> None:
    assert (await anonymous(app, "GET", CHECKLIST_URL)).status_code == 401

  async def test_get_returns_the_checklist_for_the_period_and_404s_a_foreign_one(
    self, client: httpx.AsyncClient, user: User, company: UUID, checklist: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    res = await client.get(CHECKLIST_URL)
    assert res.status_code == 200
    assert res.json()["data"]["period"]["id"] == FY_2026
    assert checklist["build"].args[0][1:] == (company, user.id, FY_2026)
    assert checklist["build"].kwargs[0] == {}
    replace(monkeypatch, closing, "build_bokslut_checklist", returns=None)
    assert (await client.get(f"/bookkeeping/fiscal-periods/{NOPE_ID}/bokslut-checklist")).status_code == 404

  async def test_patch_validates_the_body_ticks_the_item_as_the_user_and_returns_the_refreshed_checklist(
    self, client: httpx.AsyncClient, user: User, company: UUID, checklist: dict[str, Calls]
  ) -> None:
    res = await client.patch(CHECKLIST_URL, json={"item_key": "inventory_valued", "state": "done", "note": "Inventerat"})
    assert res.status_code == 200
    assert checklist["set"].args[0][1:] == (company, user.id, FY_2026, {"item_key": "inventory_valued", "state": "done", "note": "Inventerat"})
    assert (checklist["build"].args[0][1:], checklist["build"].kwargs[0]) == ((company, user.id, FY_2026), {"readiness": None})
    assert (checklist["build"].args[1][1:], checklist["build"].kwargs[1]) == ((company, user.id, FY_2026), {})
    assert (await client.patch(CHECKLIST_URL, json={"item_key": "inventory_valued", "state": "maybe"})).status_code == 400
    assert (await client.patch(CHECKLIST_URL, content=b"{", headers={"content-type": "application/json"})).status_code == 400

  async def test_patch_maps_policy_refusals_to_400_and_code_404s_a_foreign_period_and_requires_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, checklist: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "set_checklist_item", raises=closing.BokslutChecklistError("Okänt steg.", "UNKNOWN_ITEM"))
    refused = await client.patch(CHECKLIST_URL, json={"item_key": "nope", "state": "done"})
    assert refused.status_code == 400
    assert refused.json()["code"] == "UNKNOWN_ITEM"
    replace(monkeypatch, closing, "build_bokslut_checklist", returns=None)
    assert (await client.patch(f"/bookkeeping/fiscal-periods/{NOPE_ID}/bokslut-checklist", json={"item_key": "no_drafts", "state": "done"})).status_code == 404
    await make_company(session, user, role="viewer")
    assert (await client.patch(CHECKLIST_URL, json={"item_key": "no_drafts", "state": "done"})).status_code == 403


# ── /bokslut-readiness ───────────────────────────────────────────────────────────────────────────────────────
# Port of src/app/api/bookkeeping/fiscal-periods/[id]/bokslut-readiness/__tests__/route.test.ts (4): a period the
# active company does not have is a 404 with the Swedish message and nothing at error level; only a real aggregation
# failure is logged as one.

READINESS_URL = "/bookkeeping/fiscal-periods/period-1/bokslut-readiness"


def _errors(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The route's error-level entries (the test settings carry no session-timeout secret, which logs its own)."""
  return [entry for entry in logs if entry["log_level"] == "error" and not str(entry["event"]).startswith("[session-timeout]")]


class TestBokslutReadiness:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    build = replace(monkeypatch, closing, "build_bokslut_readiness_report", returns={"ready": True})
    assert (await anonymous(app, "GET", READINESS_URL)).status_code == 401
    assert build.args == []

  async def test_answers_a_period_the_company_does_not_have_with_404_and_no_error_level_log(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, closing, "build_bokslut_readiness_report", raises=coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found"))
    with capture_logs() as logs:
      res = await client.get(READINESS_URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"
    assert res.json()["error"]["message"] == "Räkenskapsperioden kunde inte hittas."
    assert _errors(logs) == []

  async def test_still_logs_a_real_aggregation_failure_at_error_level(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, closing, "build_bokslut_readiness_report", raises=RuntimeError("Fiscal period read failed: statement timeout"))
    with capture_logs() as logs:
      res = await client.get(READINESS_URL)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "YEAR_END_PREVIEW_FAILED"
    assert [entry["event"] for entry in _errors(logs)] == ["bokslut readiness aggregation failed"]

  async def test_returns_the_report_for_a_period_of_the_active_company(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    build = replace(monkeypatch, closing, "build_bokslut_readiness_report", returns={"ready": True, "reminders": []})
    with capture_logs() as logs:
      res = await client.get(READINESS_URL)
    assert res.status_code == 200
    assert res.json()["data"]["ready"] is True
    assert build.args[0][1:] == (company, user.id, "period-1")
    assert _errors(logs) == []


# ── The real services behind the routes ──────────────────────────────────────────────────────────────────────


async def test_the_route_returns_the_saved_view(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  period_id = await insert_fiscal_period(session, user.id, company)
  election = {"method": "restvarde", "opening_tax_value": 100_000, "elected_deduction": 25_000}
  url = f"/bookkeeping/fiscal-periods/{period_id}/depreciation"
  saved = await client.put(url, json=election)
  assert saved.status_code == 200, saved.text
  assert saved.json()["data"]["snapshot"]["closingTaxValue"] == 75_000
  assert (await client.get(url)).json()["data"]["tax"] == saved.json()["data"]
  assert (await client.put(url, json={**election, "elected_deduction": 25_001})).status_code == 400


async def test_the_route_ticks_an_item_and_returns_the_checklist(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  replace(monkeypatch, year_end_service, "validate_year_end_readiness", returns={"draftCount": 1, "unexplainedGaps": [], "trialBalanceBalanced": True})
  period_id = await insert_fiscal_period(session, user.id, company)
  url = f"/bookkeeping/fiscal-periods/{period_id}/bokslut-checklist"
  ticked = await client.patch(url, json={"item_key": "accruals_posted", "state": "done"})
  assert ticked.status_code == 200, ticked.text
  items = {item["key"]: item for item in ticked.json()["data"]["items"]}
  assert (items["accruals_posted"]["effective_state"], items["accruals_posted"]["done_by"]) == ("done", str(user.id))
  assert (items["no_drafts"]["auto_state"], items["voucher_gaps_explained"]["auto_state"]) == ("open", "done")
  assert (await client.get(url)).json() == ticked.json()
