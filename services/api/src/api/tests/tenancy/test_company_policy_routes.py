"""Ports of the route tests of api.companies.company_policy_endpoints (tenancy.api.05):

- src/app/api/company/accounting-policies/__tests__/route.test.ts (6)
- src/app/api/settings/data-sharing/__tests__/route.test.ts (7)
- src/app/api/settings/registered-office/from-register/__tests__/route.test.ts (7)
- src/app/api/settings/skattekonto-account/__tests__/route.test.ts (12)
- src/app/api/packages/[packageId]/__tests__/route.test.ts (6)

Requests run through the real routes and wrappers against the migrated database. Where the TS mocked the service a
route calls (fillRegisteredOfficeFromRegistry, the skattekonto account service, the operations and stageOperation),
the same function is replaced here. The data-sharing suite ran workspace's store over a mocked client; the store is a
stub until workspace lands, so its two functions are replaced with what the store answers for the mocked rows. The
accounting-policies cases that exercise closing's development-model.ts wait for it (needs_stub). Refusals whose code
the generated registry does not have yet are behind the pin of platform's structured-errors delta.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent
from api.companies import company_policy_endpoints as endpoints
from api.companies.registered_office import RegisteredOfficeFill
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.skatteverket import service as skatteverket
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import Guards
from api.tests.tenancy.test_settings_core_routes import anonymous
from api.workspace import service as workspace
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STRUCTURED_ERRORS_AT_PIN = behind_pin("files", "src/lib/errors/structured-errors.ts", "the code joins the registry with platform's delta")
DEVELOPMENT_MODEL = "src/lib/bokslut/assets/development-model.ts"


class Calls(list[tuple[Any, ...]]):
  pass


def recorder(result: Any) -> tuple[Calls, Any]:
  calls = Calls()

  async def fake(*args: Any, **kwargs: Any) -> Any:
    calls.append((*args, kwargs))
    if isinstance(result, BaseException):
      raise result
    return result

  return calls, fake


# ── /company/accounting-policies ─────────────────────────────────────────────────────────────────────────────


class TestAccountingPolicies:
  async def test_401_without_a_session(self, app: FastAPI) -> None:
    response = await anonymous(app, "PATCH", "/company/accounting-policies", json={"development_expenditure_model": "capitalise"})
    assert response.status_code == 401

  async def test_400_for_an_unknown_model_403_for_a_member_who_is_not_an_admin(
    self, client: httpx.AsyncClient, company: UUID, write_guards: Guards, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder("capitalise")
    monkeypatch.setattr(endpoints.closing, "set_development_model", fake)
    assert (await client.patch("/company/accounting-policies", json={"development_expenditure_model": "both"})).status_code == 400
    write_guards.admin = False
    assert (await client.patch("/company/accounting-policies", json={"development_expenditure_model": "capitalise"})).status_code == 403
    assert calls == []

  @pytest.mark.needs_stub(f"{DEVELOPMENT_MODEL}:setDevelopmentModel")
  async def test_saves_the_aktiveringsmodell_for_a_k3_company_and_reads_it_back(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": company})
    response = await client.patch("/company/accounting-policies", json={"development_expenditure_model": "capitalise"})
    assert response.status_code == 200
    assert response.json()["data"]["development_expenditure_model"] == "capitalise"
    audit = await session.execute(
      text("SELECT count(*) FROM audit_log WHERE company_id = :c AND table_name = 'companies' AND description ILIKE '%development%'"), {"c": company}
    )
    assert audit.scalar_one() >= 1
    read = await client.get("/company/accounting-policies")
    assert read.status_code == 200
    assert read.json()["data"]["development_expenditure_model"] == "capitalise"

  @pytest.mark.needs_stub(f"{DEVELOPMENT_MODEL}:setDevelopmentModel")
  async def test_writes_nothing_when_the_model_already_stands(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3', development_expenditure_model = 'capitalise' WHERE id = :c"), {"c": company})
    before = (await session.execute(text("SELECT count(*) FROM audit_log WHERE company_id = :c"), {"c": company})).scalar_one()
    assert (await client.patch("/company/accounting-policies", json={"development_expenditure_model": "capitalise"})).status_code == 200
    assert (await session.execute(text("SELECT count(*) FROM audit_log WHERE company_id = :c"), {"c": company})).scalar_one() == before

  async def test_500_when_the_database_refuses_the_write(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake = recorder(RuntimeError("unauthorized accounting policy change"))
    monkeypatch.setattr(endpoints.closing, "set_development_model", fake)
    assert (await client.patch("/company/accounting-policies", json={"development_expenditure_model": "capitalise"})).status_code == 500

  @STRUCTURED_ERRORS_AT_PIN
  async def test_422_for_a_k2_company_and_when_capitalised_own_development_would_be_left_behind(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for reason, model in (("not_k3", "capitalise"), ("capitalised_assets", "expense")):
      _, fake = recorder(endpoints.closing.DevelopmentModelRefusedError(reason))
      monkeypatch.setattr(endpoints.closing, "set_development_model", fake)
      response = await client.patch("/company/accounting-policies", json={"development_expenditure_model": model})
      assert response.status_code == 422
      assert response.json()["error"]["code"] == "DEVELOPMENT_MODEL_REFUSED"


# ── /settings/data-sharing ───────────────────────────────────────────────────────────────────────────────────


class TestDataSharing:
  async def test_get_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/data-sharing")).status_code == 401

  async def test_answers_the_companys_choices_with_the_defaults_filled_in(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder({"ai": False, "pooling": True, "contribution": False})
    monkeypatch.setattr(workspace, "read_company_data_choices", fake)
    response = await client.get("/settings/data-sharing")
    assert response.status_code == 200
    assert response.json()["data"] == {"ai": False, "pooling": True, "contribution": False}
    assert calls[0][1] == company

  async def test_patch_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", "/settings/data-sharing", json={"ai": False})).status_code == 401

  async def test_403_for_a_member_who_is_not_an_owner_or_admin_before_anything_is_written(
    self, client: httpx.AsyncClient, company: UUID, write_guards: Guards, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder(workspace.SetDataChoiceResult(ok=True))
    monkeypatch.setattr(workspace, "set_company_data_choice", fake)
    write_guards.admin = False
    assert (await client.patch("/settings/data-sharing", json={"ai": False})).status_code == 403
    assert calls == []

  async def test_400_on_an_empty_or_unknown_choice(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch("/settings/data-sharing", json={})).status_code == 400
    assert (await client.patch("/settings/data-sharing", json={"marketing": True})).status_code == 400
    assert (await client.patch("/settings/data-sharing", json={"ai": "off"})).status_code == 400

  async def test_writes_each_choice_sent_and_answers_the_new_state(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    writes, write = recorder(workspace.SetDataChoiceResult(ok=True, unchanged=False, enabled=False))
    _, read = recorder({"ai": False, "pooling": False, "contribution": False})
    monkeypatch.setattr(workspace, "set_company_data_choice", write)
    monkeypatch.setattr(workspace, "read_company_data_choices", read)
    response = await client.patch("/settings/data-sharing", json={"ai": False, "pooling": False})
    assert response.status_code == 200
    assert response.json()["data"] == {"ai": False, "pooling": False, "contribution": False}
    assert [(w[-1]["choice"], w[-1]["enabled"], w[-1]["decided_by"], w[-1]["company_id"]) for w in writes] == [
      ("ai", False, user.id, company),
      ("pooling", False, user.id, company),
    ]
    assert workspace.DATA_CHOICE_CONFIG_KEYS["pooling"] == "data:pooling"

  async def test_403_when_the_database_refuses_the_decider(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    _, write = recorder(workspace.SetDataChoiceResult(ok=False, code="DATA_CHOICE_ADMIN_REQUIRED"))
    monkeypatch.setattr(workspace, "set_company_data_choice", write)
    assert (await client.patch("/settings/data-sharing", json={"contribution": True})).status_code == 403


# ── /settings/registered-office/from-register ─────────────────────────────────────────────────────────────────

FROM_REGISTER = "/settings/registered-office/from-register"


class TestRegisteredOfficeFromRegister:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, fake = recorder(RegisteredOfficeFill("filled", "Göteborg"))
    monkeypatch.setattr(endpoints, "fill_registered_office_from_registry", fake)
    assert (await anonymous(app, "POST", FROM_REGISTER)).status_code == 401
    assert calls == []

  async def test_returns_403_for_a_member_who_is_not_owner_or_admin_before_the_register_is_asked(
    self, client: httpx.AsyncClient, company: UUID, write_guards: Guards, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder(RegisteredOfficeFill("filled", "Göteborg"))
    monkeypatch.setattr(endpoints, "fill_registered_office_from_registry", fake)
    write_guards.admin = False
    assert (await client.post(FROM_REGISTER)).status_code == 403
    assert calls == []

  async def test_fills_the_sate_of_the_active_company_and_says_so(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, fake = recorder(RegisteredOfficeFill("filled", "Göteborg"))
    monkeypatch.setattr(endpoints, "fill_registered_office_from_registry", fake)
    response = await client.post(FROM_REGISTER)
    assert response.status_code == 200
    assert response.json() == {"data": {"status": "filled", "registered_office": "Göteborg"}}
    # The active company's, with a wait shorter than company creation's: the page holds its first paint for it.
    assert calls[0][1] == company
    assert calls[0][-1] == {"deadline_ms": 3_000}

  @pytest.mark.parametrize(
    ("fill", "body"),
    [
      (RegisteredOfficeFill("present", "Stockholm"), {"status": "present", "registered_office": "Stockholm"}),
      (RegisteredOfficeFill("not_found"), {"status": "not_found"}),
      (RegisteredOfficeFill("not_saved"), {"status": "not_saved"}),
    ],
  )
  async def test_answers_200_with_the_outcome_when_nothing_was_stored(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, fill: RegisteredOfficeFill, body: dict[str, str]
  ) -> None:
    _, fake = recorder(fill)
    monkeypatch.setattr(endpoints, "fill_registered_office_from_registry", fake)
    response = await client.post(FROM_REGISTER)
    assert response.status_code == 200
    assert response.json() == {"data": body}

  async def test_answers_500_when_the_settings_could_not_be_read_or_written(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, fake = recorder(RuntimeError("Failed to store the registered office: write refused"))
    monkeypatch.setattr(endpoints, "fill_registered_office_from_registry", fake)
    assert (await client.post(FROM_REGISTER)).status_code == 500


# ── /settings/skattekonto-account ────────────────────────────────────────────────────────────────────────────

SKATTEKONTO = "/settings/skattekonto-account"
TRANSFER = f"{SKATTEKONTO}/transfer-draft"
STATE = {
  "entity_type": "enskild_firma",
  "account": "2012",
  "chosen": "2012",
  "choices": ["1630", "2012"],
  "books_suggest": "2012",
  "as_of": "2026-10-14",
  "balances": [{"account": "1630", "balance": 500}, {"account": "2012", "balance": 0}],
}


class TestSkattekontoAccount:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", SKATTEKONTO)).status_code == 401

  async def test_returns_the_account_the_choice_and_what_sits_on_each_account(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder(OperationOutcome(ok=True, data=STATE))
    monkeypatch.setattr(skatteverket, "get_skattekonto_account_state", fake)
    response = await client.get(SKATTEKONTO)
    assert response.status_code == 200
    assert response.json() == {"data": STATE}
    assert (calls[0][0].company_id, calls[0][0].user_id) == (company, user.id)

  async def test_view_account_answers_the_account_alone(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get(SKATTEKONTO, params={"view": "account"})
    assert response.status_code == 200
    assert response.json() == {"data": {"account": "1630"}}

  async def test_put_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PUT", SKATTEKONTO, json={"account": "2012"})).status_code == 401

  async def test_put_returns_403_for_a_member_who_is_not_owner_or_admin_before_validating_or_writing(
    self, client: httpx.AsyncClient, company: UUID, write_guards: Guards, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder(OperationOutcome(ok=True, data={}))
    monkeypatch.setattr(skatteverket, "set_skattekonto_account", fake)
    write_guards.admin = False
    assert (await client.put(SKATTEKONTO, json={"account": "nope"})).status_code == 403
    assert calls == []

  async def test_put_returns_400_for_an_account_that_is_neither_1630_nor_2012(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls, fake = recorder(OperationOutcome(ok=True, data={}))
    monkeypatch.setattr(skatteverket, "set_skattekonto_account", fake)
    assert (await client.put(SKATTEKONTO, json={"account": "1930"})).status_code == 400
    assert calls == []

  async def test_stores_the_choice_and_answers_with_the_new_state_and_what_is_left_on_the_old_account(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    data = {"state": STATE, "previous_account": "1630", "left_on_previous": 500}
    calls, fake = recorder(OperationOutcome(ok=True, data=data))
    monkeypatch.setattr(skatteverket, "set_skattekonto_account", fake)
    response = await client.put(SKATTEKONTO, json={"account": "2012"})
    assert response.status_code == 200
    assert response.json() == {"data": data}
    assert (calls[0][0].company_id, calls[0][1]) == (company, "2012")

  @STRUCTURED_ERRORS_AT_PIN
  async def test_maps_the_services_refusal_for_an_aktiebolag_to_400_with_its_code(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    details = {"account": "2012", "allowed": ["1630"], "entity_type": "aktiebolag"}
    _, fake = recorder(OperationOutcome(ok=False, code="SKATTEKONTO_ACCOUNT_NOT_ALLOWED", details=details))
    monkeypatch.setattr(skatteverket, "set_skattekonto_account", fake)
    response = await client.put(SKATTEKONTO, json={"account": "2012"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "SKATTEKONTO_ACCOUNT_NOT_ALLOWED"

  async def test_transfer_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", TRANSFER, json={})).status_code == 401

  async def test_transfer_returns_400_for_a_date_that_is_no_date(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, fake = recorder(OperationOutcome(ok=True, data={}))
    monkeypatch.setattr(skatteverket, "create_skattekonto_transfer_draft", fake)
    assert (await client.post(TRANSFER, json={"entry_date": "2026-13-45"})).status_code == 400
    assert calls == []

  async def test_creates_the_draft_and_answers_201_with_its_id(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    data = {"journal_entry_id": "je-1", "entry_date": "2026-10-14", "from_account": "1630", "to_account": "2012", "amount": 500}
    calls, fake = recorder(OperationOutcome(ok=True, created=True, data=data))
    monkeypatch.setattr(skatteverket, "create_skattekonto_transfer_draft", fake)
    response = await client.post(TRANSFER, json={})
    assert response.status_code == 201
    assert response.json()["data"]["journal_entry_id"] == "je-1"
    assert calls[0][1] == {}

  @STRUCTURED_ERRORS_AT_PIN
  async def test_answers_409_when_nothing_is_left_to_move(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake = recorder(OperationOutcome(ok=False, code="SKATTEKONTO_TRANSFER_NOTHING_TO_MOVE", details={}))
    monkeypatch.setattr(skatteverket, "create_skattekonto_transfer_draft", fake)
    assert (await client.post(TRANSFER, json={})).status_code == 409

  async def test_answers_400_telling_the_user_to_create_the_year_when_no_open_period_covers_the_date(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, fake = recorder(OperationOutcome(ok=False, code="NO_OPEN_PERIOD_FOR_DATE", details={"entry_date": "2027-01-05"}))
    monkeypatch.setattr(skatteverket, "create_skattekonto_transfer_draft", fake)
    response = await client.post(TRANSFER, json={})
    assert response.status_code == 400
    assert "NO_OPEN_PERIOD_FOR_DATE" in response.text
    assert "Skapa eller öppna räkenskapsåret" in response.text

  async def test_transfer_is_refused_for_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    calls, fake = recorder(OperationOutcome(ok=True, data={}))
    monkeypatch.setattr(skatteverket, "create_skattekonto_transfer_draft", fake)
    assert (await client.post(TRANSFER, json={})).status_code == 403
    assert calls == []


# ── /packages/{package_id} ───────────────────────────────────────────────────────────────────────────────────


class FakeOperation:
  def __init__(self, op_id: str, outcome: Any) -> None:
    self.id = op_id
    self.outcome = outcome
    self.calls: list[tuple[Any, ...]] = []

  async def run(self, ctx: Any, input_: Any, *, dry_run: bool) -> Any:
    self.calls.append((ctx, input_, dry_run))
    return self.outcome


class TestPackageSwitch:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/packages/payroll", json={"enabled": False})).status_code == 401

  async def test_returns_400_for_a_body_without_enabled(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/packages/payroll", json={})).status_code == 400

  @STRUCTURED_ERRORS_AT_PIN
  async def test_refuses_bokforing_and_an_unknown_package(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, stage = recorder({"ok": True})
    monkeypatch.setattr(agent, "stage_operation", stage)
    for package_id in ("bookkeeping", "nope"):
      response = await client.post(f"/packages/{package_id}", json={"enabled": False})
      assert response.status_code == 400, package_id
      assert response.json()["error"]["code"] == "PACKAGE_NOT_SWITCHABLE"
    assert calls == []

  async def test_answers_the_dry_run_of_switching_off(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    preview = {"package_id": "payroll", "package": "Lön", "change": "Stäng av", "winding_down": True, "open_obligations": ["unfiled_agi"]}
    disable = FakeOperation("packages.disable", OperationOutcome(ok=True, dry_run=True, preview=preview))
    monkeypatch.setattr(agent, "PACKAGES_DISABLE", disable)
    calls, stage = recorder({"ok": True})
    monkeypatch.setattr(agent, "stage_operation", stage)
    response = await client.post("/packages/payroll", json={"enabled": False, "dry_run": True})
    assert response.status_code == 200
    assert response.json()["data"] == preview
    [(ctx, input_, dry_run)] = disable.calls
    assert (ctx.company_id, ctx.user_id, input_, dry_run) == (company, user.id, {"package_id": "payroll"}, True)
    assert calls == []

  @STRUCTURED_ERRORS_AT_PIN
  async def test_passes_a_refusal_of_switching_on_through_in_the_dashboard_envelope(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal = OperationOutcome(ok=False, code="PACKAGE_NOT_IN_PLAN", message_sv="Bank ingår inte i företagets abonnemang.")
    monkeypatch.setattr(agent, "PACKAGES_ENABLE", FakeOperation("packages.enable", refusal))
    response = await client.post("/packages/bank", json={"enabled": True, "dry_run": True})
    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("PACKAGE_NOT_IN_PLAN", "Bank ingår inte i företagets abonnemang.")

  async def test_stages_the_switch_as_the_signed_in_user_and_answers_the_pending_operation(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    staged = {
      "ok": True,
      "dryRun": False,
      "plan": {
        "pendingType": "enable_package",
        "title": "Slå på Lön",
        "params": {"package_id": "payroll"},
        "preview": {"package": "Lön", "change": "Slå på"},
        "extras": {},
      },
      "row": {"id": "op-1"},
      "previewToken": "tok",
    }
    calls, stage = recorder(staged)
    monkeypatch.setattr(agent, "stage_operation", stage)
    response = await client.post("/packages/payroll", json={"enabled": True})
    assert response.status_code == 200
    assert response.json()["data"] == {
      "pending_operation_id": "op-1",
      "operation_type": "enable_package",
      "title": "Slå på Lön",
      "preview": {"package": "Lön", "change": "Slå på"},
    }
    [(op, ctx, input_, actor, options)] = calls
    assert op is agent.PACKAGES_ENABLE
    assert (ctx.company_id, ctx.user_id) == (company, user.id)
    assert (input_, actor, options) == ({"package_id": "payroll"}, {"type": "user", "label": user.email}, {"dry_run": False})
