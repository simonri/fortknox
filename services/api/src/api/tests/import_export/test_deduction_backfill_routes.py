"""Port of src/extensions/general/arcim-migration/lib/__tests__/deduction-backfill-routes.test.ts (9 cases): GET and POST
/deduction-backfill, the runner faked as there and the write check against real memberships."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.migration_providers import deduction_backfill
from api.migration_providers.deduction_backfill_routes import deduction_backfill_routes, run, status
from api.migration_providers.extension import arcim_migration_extension
from api.models.user import User
from api.tests.import_export.arcim import Fake, Fakes, context, insert_row, json_of, make_request
from api.tests.parties.conftest import anonymous, as_viewer
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

URL = "/extensions/ext/arcim-migration/deduction-backfill"
REPORT: dict[str, Any] = {
  "mode": "apply",
  "complete": True,
  "stopReason": None,
  "candidates": 1,
  "processed": 1,
  "buckets": {},
  "skipped": {},
  "review": [],
  "doubleRequests": [],
  "applied": {"invoices": 1, "amount": Decimal("3750.00"), "statusRepaired": 0},
  "failures": [],
}


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> Fake:
  return Fakes(monkeypatch).patch(deduction_backfill, "run_deduction_backfill", REPORT)


async def post(session: AsyncSession, user: User, company: UUID, body: Any, ctx: Any = None) -> Response:
  return await run(make_request("https://example.test/deduction-backfill", method="POST", body=body), ctx or _context(session, user, company))


def _context(session: AsyncSession, user: User, company: UUID) -> Any:
  return context(session, user_id=user.id, company_id=company)


class TestPost:
  async def test_declares_the_write_gate_for_the_dispatcher(self) -> None:
    [route] = [route for route in arcim_migration_extension.api_routes if (route.method, route.path) == ("POST", "/deduction-backfill")]
    assert route.require_write is True
    assert route in deduction_backfill_routes

  @pytest.mark.parametrize("body", [{}, {"mode": "delete"}, {"mode": "apply", "companyId": "foreign"}, "not an object"])
  async def test_rejects_invalid_or_extended_input(self, session: AsyncSession, user: User, company: UUID, runner: Fake, body: Any) -> None:
    assert (await post(session, user, company, body)).status_code == 400
    assert runner.calls == []

  @pytest.mark.parametrize("role", ["viewer", None])
  async def test_refuses_a_caller_without_write_access_before_running(
    self, session: AsyncSession, user: User, company: UUID, runner: Fake, role: str | None
  ) -> None:
    if role:
      await as_viewer(session, company, user)
    else:
      await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
    assert (await post(session, user, company, {"mode": "preview"})).status_code == 403
    assert runner.calls == []

  @pytest.mark.parametrize(
    ("code", "http_status", "message", "message_en"),
    [
      ("NOT_APPLICABLE", 404, "Företaget har inga fakturor flyttade från Visma.", "The company has no invoices moved from Visma."),
      (
        "IMPORT_RUNNING",
        409,
        "Flytten från Visma pågår fortfarande. Vänta tills den är klar och försök igen.",
        "The move from Visma is still running. Wait until it has finished and try again.",
      ),
      ("RECONNECT_REQUIRED", 409, "Anslut Visma igen för att hämta fakturornas uppgifter.", "Connect Visma again to fetch the invoice details."),
      (
        "DIFFERENT_COMPANY",
        409,
        "Visma-anslutningen gäller ett annat företag än det som flyttades hit.",
        "The Visma connection is for a different company than the one moved here.",
      ),
    ],
  )
  async def test_answers_each_refusal(
    self, session: AsyncSession, user: User, company: UUID, runner: Fake, code: str, http_status: int, message: str, message_en: str
  ) -> None:
    runner.answer = code
    response = await post(session, user, company, {"mode": "preview"})
    assert response.status_code == http_status
    assert json_of(response) == {"error": {"code": f"MIGRATED_DEDUCTION_{code}", "message": message, "message_en": message_en}}

  @pytest.mark.parametrize("mode", ["preview", "apply"])
  async def test_runs_for_the_server_company_and_returns_the_report(self, session: AsyncSession, user: User, company: UUID, runner: Fake, mode: str) -> None:
    runner.answer = {**REPORT, "mode": mode}
    response = await post(session, user, company, {"mode": mode})
    assert response.status_code == 200
    assert json_of(response) == {"data": {**REPORT, "mode": mode, "applied": {"invoices": 1, "amount": 3750, "statusRepaired": 0}}}
    [((ctx,), options)] = runner.calls
    assert (ctx.session, ctx.company_id, ctx.user_id) == (session, company, user.id)
    assert options == {"mode": mode, "budget_ms": 600_000}

  async def test_answers_500_and_logs_when_the_run_throws(self, session: AsyncSession, user: User, company: UUID, runner: Fake) -> None:
    failure = RuntimeError("database unavailable")
    runner.answer = failure
    ctx = _context(session, user, company)
    response = await post(session, user, company, {"mode": "apply"}, ctx)
    assert response.status_code == 500
    assert json_of(response)["error"] == {
      "code": "MIGRATED_DEDUCTION_FAILED",
      "message": "Skattereduktionerna kunde inte hämtas. Inget har ändrats som inte redan var klart, försök igen.",
      "message_en": "The tax deductions could not be fetched. Nothing that was not already done has changed, try again.",
    }
    [(_message, logged, fields)] = ctx.log.of("error")
    assert (logged, fields) == (failure, {"mode": "apply"})


class TestStatus:
  async def _ask(self, session: AsyncSession, user: User, company: UUID, ctx: Any = None) -> Response:
    return await status(make_request("https://example.test/deduction-backfill"), ctx or _context(session, user, company))

  async def test_reports_applicability_and_a_running_import_uncached(self, session: AsyncSession, user: User, company: UUID) -> None:
    owner = {"company_id": company, "user_id": user.id, "provider": "visma", "account_key": "5566778899"}
    await insert_row(session, "migration_source_records", **owner, resource="salesInvoices", source_id="v-1", target_id=company)
    assert json_of(await self._ask(session, user, company)) == {"data": {"applicable": True, "importRunning": False}}
    await insert_row(session, "migration_jobs", **owner, resources=["salesInvoices"], state="queued")
    response = await self._ask(session, user, company)
    assert (response.status_code, response.headers["cache-control"]) == (200, "no-store")
    assert json_of(response) == {"data": {"applicable": True, "importRunning": True}}

  async def test_does_not_ask_about_an_import_when_the_step_does_not_apply(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    running = Fakes(monkeypatch).patch(deduction_backfill, "is_provider_import_running", True)
    assert json_of(await self._ask(session, user, company)) == {"data": {"applicable": False, "importRunning": False}}
    assert running.calls == []

  async def test_answers_500_when_the_lookup_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(text("ALTER TABLE migration_source_records RENAME TO migration_source_records_hidden"))
    ctx = _context(session, user, company)
    response = await self._ask(session, user, company, ctx)
    assert (response.status_code, json_of(response)["error"]["code"]) == (500, "MIGRATED_DEDUCTION_FAILED")
    assert len(ctx.log.of("error")) == 1


@pytest.mark.usefixtures("arcim_registered")
class TestThroughTheDispatcher:
  async def test_needs_a_session(self, app: FastAPI, company: UUID) -> None:
    for method in ("GET", "POST"):
      assert (await anonymous(app, method, URL)).status_code == 401

  async def test_answers_the_owner_and_refuses_a_viewers_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    response = await client.post(URL, json={"mode": "preview"})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "MIGRATED_DEDUCTION_NOT_APPLICABLE")
    await as_viewer(session, company, user)
    assert (await client.get(URL)).json() == {"data": {"applicable": False, "importRunning": False}}
    assert (await client.post(URL, json={"mode": "preview"})).status_code == 403
