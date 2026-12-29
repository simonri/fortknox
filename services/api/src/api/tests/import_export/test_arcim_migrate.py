"""Ports of src/extensions/general/arcim-migration/__tests__/: migrate-guard.test.ts (10), migrate-route-options.test.ts
(4), migrate-provider-error-mapping.test.ts (2), migrate-stream.test.ts (3), reconcile-route.test.ts (12) and
provider-refusal-log-level.test.ts (6): POST /migrate and POST /reconcile.

The orchestrator and the repair passes are replaced, as in the TS; the guard's sie_imports and the consents are real
rows, so what counts as a completed import is the database's answer."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, cast
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import bulk_reconcile_supplier_vouchers as bulk_reconcile
from api.migration_providers import (
  complete_bokio_supplier_invoices,
  migrate_routes,
  migration_run,
  provider_client,
  refresh_migrated_payment_state,
  relink_registration_vouchers,
  sie_routes,
)
from api.migration_providers.provider_errors import ProviderCallError
from api.models.user import User
from api.supplier_invoices.inbox_common import own_sessions
from api.tests.import_export.arcim import Fakes, LogSpy, context, insert_consent, insert_sie_import, json_of, make_request, visma_module_refusal
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response, StreamingResponse

pytestmark = pytest.mark.asyncio

MIGRATION = "https://api.example.test/extensions/ext/arcim-migration"
NDJSON = {"accept": "application/x-ndjson"}
RESULTS = {"customers": {"total": 5, "imported": 5, "updated": 0, "skipped": 0, "skipReasons": {}}, "stepErrors": []}


class Migration:
  """One company with a connection, and the calls the wizard makes for it."""

  def __init__(self, session: AsyncSession, user: User, company: UUID, fakes: Fakes) -> None:
    self.session, self.user, self.company, self.fakes = session, user, company, fakes
    self.ctx = context(session, user_id=user.id, company_id=company)

  @property
  def log(self) -> LogSpy:
    return cast(LogSpy, self.ctx.log)

  async def connected(self, provider: str, *, status: int = 1) -> str:
    return await insert_consent(self.session, self.company, provider=provider, status=status)

  async def imported(self, **values: Any) -> None:
    await insert_sie_import(self.session, self.company, self.user.id, **values)

  async def migrate(self, consent_id: str | None, headers: dict[str, str] | None = None, **body: Any) -> Response:
    sent = {"consentId": consent_id, **body} if consent_id else body
    return await migrate_routes.migrate(make_request(f"{MIGRATION}/migrate", method="POST", body=sent, headers=headers), self.ctx)

  async def reconcile(self, **body: Any) -> Response:
    return await migrate_routes.reconcile(make_request(f"{MIGRATION}/reconcile", method="POST", body=body or None), self.ctx)

  async def consent_status(self, consent_id: str) -> int:
    return (await self.session.execute(text("SELECT status FROM provider_consents WHERE id = :id"), {"id": consent_id})).scalar_one()

  def options(self) -> migration_run.MigrationOptions:
    return cast(migration_run.MigrationOptions, self.fakes.execute_migration.args[-1][0])


@pytest_asyncio.fixture
async def run(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Migration:
  fakes = Fakes(monkeypatch)
  fakes.patch(migration_run, "execute_migration", RESULTS)
  return Migration(session, user, company, fakes)


async def lines_of(response: Response) -> list[dict[str, Any]]:
  body = "".join([chunk.decode() for chunk in [bytes(c) async for c in cast(AsyncIterator[bytes], cast(StreamingResponse, response).body_iterator)]])
  assert body.endswith("\n")
  return [json.loads(line) for line in body.splitlines()]


def error_of(response: Response) -> dict[str, Any]:
  return cast(dict[str, Any], json_of(response)["error"])


class TestSieImportGuard:
  async def test_needs_a_consent_id(self, run: Migration) -> None:
    assert (await run.migrate(None)).status_code == 400
    assert not run.fakes.execute_migration.calls

  async def test_blocks_a_provider_without_a_completed_import(self, run: Migration) -> None:
    response = await run.migrate(await run.connected("visma"), importAssets=True)
    assert (response.status_code, error_of(response)["code"]) == (409, "PROVIDER_SIE_IMPORT_REQUIRED")
    # Visma serves no SIE over its API: the static text is the right instruction.
    assert "ladda upp en sie-fil" in error_of(response)["message"].lower()
    assert not run.fakes.execute_migration.calls

  @pytest.mark.parametrize("provider", ["visma", "fortnox"])
  async def test_allows_it_once_a_completed_import_exists(self, run: Migration, provider: str) -> None:
    await run.imported()
    assert (await run.migrate(await run.connected(provider), importAssets=True)).status_code == 200
    assert len(run.fakes.execute_migration.calls) == 1

  async def test_blocks_fortnox_too_and_points_at_the_wizards_checkbox(self, run: Migration) -> None:
    response = await run.migrate(await run.connected("fortnox"), importAssets=True)
    error = error_of(response)
    assert (response.status_code, error["code"]) == (409, "PROVIDER_SIE_IMPORT_REQUIRED")
    assert not run.fakes.execute_migration.calls
    for message in (error["message"], error["message_en"]):
      assert "Bokföringsdata (SIE)" in message
      assert "ladda upp" not in message.lower()
      assert "upload" not in message.lower()

  @pytest.mark.parametrize("body", [{"importCompanyInfo": True, "importAssets": False}, {"importCompanyInfo": True}])
  async def test_company_info_alone_is_not_gated(self, run: Migration, body: dict[str, Any]) -> None:
    """An omitted importAssets behaves as it did before the option existed."""
    assert (await run.migrate(await run.connected("fortnox"), **body)).status_code == 200
    assert run.options().import_assets is False

  @pytest.mark.parametrize("company_info", [True, False])
  async def test_the_asset_register_is_gated_with_or_without_company_info(self, run: Migration, company_info: bool) -> None:
    response = await run.migrate(await run.connected("fortnox"), importCompanyInfo=company_info, importAssets=True)
    assert response.status_code == 409
    assert not run.fakes.execute_migration.calls

  @pytest.mark.parametrize("row", [{"status": "failed"}, {"job_state": "undoing", "job_phase": "undo"}, "another company"])
  async def test_an_import_that_is_not_in_place_does_not_count(self, run: Migration, row: Any) -> None:
    if row == "another company":
      other = await make_company(run.session, run.user, active=False)
      await insert_sie_import(run.session, other, run.user.id)
    else:
      await run.imported(**row)
    assert (await run.migrate(await run.connected("visma"), importAssets=True)).status_code == 409

  async def test_another_companys_consent_is_not_found(self, run: Migration) -> None:
    other = await make_company(run.session, run.user, active=False)
    response = await run.migrate(await insert_consent(run.session, other))
    assert (response.status_code, error_of(response)["code"]) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert not run.fakes.execute_migration.calls


class TestOptions:
  @pytest.mark.parametrize("flag", ["importCustomers", "importSuppliers", "importSalesInvoices", "importSupplierInvoices"])
  async def test_refuses_the_registers(self, run: Migration, flag: str) -> None:
    await run.imported()
    response = await run.migrate(await run.connected("fortnox"), **cast(dict[str, Any], {flag: True}))
    assert (response.status_code, error_of(response)["code"]) == (409, "PROVIDER_REGISTERS_VIA_JOB")
    assert not run.fakes.execute_migration.calls

  async def test_runs_the_asset_register(self, run: Migration) -> None:
    await run.imported()
    consent_id = await run.connected("fortnox")
    assert (await run.migrate(consent_id, importAssets=True)).status_code == 200
    options = run.options()
    assert (options.consent_id, options.company_id, options.user_id) == (consent_id, str(run.company), str(run.user.id))
    assert (options.import_assets, options.import_company_info, options.reconcile_vouchers) == (True, True, True)

  @pytest.mark.parametrize(("sent", "proven"), [({"grantProven": True}, True), ({"grantProven": "yes"}, False), ({}, False)])
  async def test_grant_proven_only_when_the_client_asserts_it(self, run: Migration, sent: dict[str, Any], proven: bool) -> None:
    await run.migrate(await run.connected("fortnox"), **sent)
    assert run.options().grant_proven is proven

  @pytest.mark.parametrize(("sent", "suggests"), [({"suggestParties": False}, False), ({}, True)])
  async def test_suggest_parties_defaults_on_for_an_older_client(self, run: Migration, sent: dict[str, Any], suggests: bool) -> None:
    await run.migrate(await run.connected("fortnox"), **sent)
    assert run.options().suggest_parties is suggests


class TestErrorMapping:
  async def test_names_an_inactive_visma_api_module(self, run: Migration) -> None:
    run.fakes.execute_migration.answer = visma_module_refusal()
    response = await run.migrate(await run.connected("visma"))
    assert (response.status_code, error_of(response)["code"]) == (403, "PROVIDER_API_MODULE_INACTIVE")
    assert "Appar och tillägg" in error_of(response)["message"]

  async def test_passes_step_errors_through_on_success(self, run: Migration) -> None:
    step = {"step": "suppliers", "code": "PROVIDER_UPSTREAM_ERROR", "message": "Leverantören svarade med ett fel. Försök igen om en stund."}
    run.fakes.execute_migration.answer = {**RESULTS, "stepErrors": [step]}
    consent_id = await run.connected("visma", status=0)
    response = await run.migrate(consent_id)
    assert (response.status_code, json_of(response)) == (200, {"success": True, "results": {**RESULTS, "stepErrors": [step]}})
    assert await run.consent_status(consent_id) == 1


class TestStream:
  async def test_streams_progress_then_done(self, run: Migration) -> None:
    async def execute(_options: Any, *, on_progress: Any) -> Any:
      on_progress({"status": "fetching", "currentStep": "Ansluter till Visma eEkonomi...", "progress": 5})
      on_progress({"status": "importing", "currentStep": "Importerar kunder...", "progress": 20})
      on_progress({"status": "completed", "currentStep": "Klart!", "progress": 100})
      return RESULTS

    run.fakes.execute_migration.answer = execute
    consent_id = await run.connected("visma", status=0)
    response = await run.migrate(consent_id, NDJSON)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson; charset=utf-8"
    assert (response.headers["cache-control"], response.headers["x-accel-buffering"]) == ("no-store", "no")
    events = await lines_of(response)
    assert events[0] == {"kind": "progress", "status": "fetching", "currentStep": "Ansluter till Visma eEkonomi...", "progress": 5}
    assert [event.get("progress") for event in events] == [5, 20, 100, None]
    assert events[3] == {"kind": "done", "success": True, "results": RESULTS}
    assert await run.consent_status(consent_id) == 1

  async def test_ends_with_the_structured_envelope_when_the_run_fails(self, run: Migration) -> None:
    async def execute(_options: Any, *, on_progress: Any) -> Any:
      on_progress({"status": "fetching", "progress": 5})
      raise visma_module_refusal()

    run.fakes.execute_migration.answer = execute
    consent_id = await run.connected("visma", status=0)
    response = await run.migrate(consent_id, NDJSON)
    assert response.status_code == 200
    events = await lines_of(response)
    assert [event["kind"] for event in events] == ["progress", "error"]
    assert events[1]["error"]["code"] == "PROVIDER_API_MODULE_INACTIVE"
    assert "Appar och tillägg" in events[1]["error"]["message"]
    assert await run.consent_status(consent_id) == 0

  async def test_a_reader_that_leaves_does_not_stop_the_run(self, run: Migration) -> None:
    seen, go = asyncio.Event(), asyncio.Event()

    async def execute(_options: Any, *, on_progress: Any) -> Any:
      on_progress({"status": "fetching", "progress": 5})
      seen.set()
      await go.wait()
      return RESULTS

    run.fakes.execute_migration.answer = execute
    consent_id = await run.connected("visma", status=0)
    response = cast(StreamingResponse, await run.migrate(consent_id, NDJSON))
    reader = cast(Any, response.body_iterator)
    assert json.loads(await anext(reader))["progress"] == 5
    await seen.wait()
    await reader.aclose()
    (task,) = migrate_routes._running
    go.set()
    await task
    assert await run.consent_status(consent_id) == 1

  async def test_answers_plain_json_without_the_accept_header(self, run: Migration) -> None:
    response = await run.migrate(await run.connected("visma"))
    assert response.headers["content-type"] == "application/json"
    assert json_of(response) == {"success": True, "results": RESULTS}


class TestLogLevel:
  """A provider's refusal is the customer's own state there: a warning. Anything else stays an error."""

  def logged(self, log: LogSpy, message: str) -> tuple[int, int]:
    return tuple(sum(1 for args in log.of(level) if args[0] == message) for level in ("warn", "error"))  # type: ignore[return-value]

  @pytest.mark.parametrize(
    ("where", "error", "status", "levels"),
    [
      ("fetch_company_info_direct", visma_module_refusal(), 403, (1, 0)),
      (
        "resolve_consent",
        ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "Fortnox credential resolution failed (PROVIDER_AUTH_EXPIRED)"),
        401,
        (1, 0),
      ),
      ("resolve_consent", RuntimeError('relation "provider_consents" does not exist'), 500, (0, 1)),
    ],
  )
  async def test_preview(self, run: Migration, where: str, error: Exception, status: int, levels: tuple[int, int]) -> None:
    run.fakes.patch(provider_client, "resolve_consent", {"consent": {"provider": "visma"}, "accessToken": "tok", "providerCompanyId": None})
    run.fakes.patch(provider_client, "fetch_company_info_direct")
    getattr(run.fakes, where).answer = error
    request = make_request(f"{MIGRATION}/preview", params={"consentId": await run.connected("visma")})
    assert (await sie_routes.preview(request, run.ctx)).status_code == status
    assert self.logged(run.log, "arcim preview failed") == levels

  @pytest.mark.parametrize("headers", [None, NDJSON])
  @pytest.mark.parametrize(("error", "levels"), [(visma_module_refusal(), (1, 0)), (TypeError("Cannot read properties of undefined"), (0, 1))])
  async def test_migrate(self, run: Migration, headers: dict[str, str] | None, error: Exception, levels: tuple[int, int]) -> None:
    run.fakes.execute_migration.answer = error
    response = await run.migrate(await run.connected("visma"), headers)
    if headers:
      assert (await lines_of(response))[-1]["kind"] == "error"
    assert self.logged(run.log, "arcim migration failed") == levels


PAYMENT_RESULT = {"scanned": 3, "autoLinked": 2, "ambiguous": 0, "unmatched": 1, "links": [], "review": []}
LINK_RESULT = {"scanned": 2, "linked": 1, "refNotFetched": 1, "ambiguous": 0, "amountMismatch": 0, "providerInvoices": 2, "matched": 2, "unmatched": 0}
REFRESH_RESULT = {"providerInvoices": 4, "matched": 3, "updated": 2, "unchanged": 1, "unmatched": 1, "dryRun": False}


class TestReconcile:
  @pytest.fixture(autouse=True)
  def _passes(self, run: Migration) -> None:
    run.fakes.patch(bulk_reconcile, "reconcile_supplier_invoice_vouchers", PAYMENT_RESULT)
    run.fakes.patch(relink_registration_vouchers, "relink_registration_vouchers", LINK_RESULT)
    run.fakes.patch(refresh_migrated_payment_state, "refresh_migrated_supplier_payment_state", REFRESH_RESULT)

  async def test_without_a_consent_runs_the_payment_reconcile_only(self, run: Migration) -> None:
    response = await run.reconcile(dryRun=True)
    assert (response.status_code, json_of(response)) == (200, {"success": True, "dryRun": True, "result": PAYMENT_RESULT})
    assert run.fakes.reconcile_supplier_invoice_vouchers.calls == [((), {"company_id": str(run.company), "user_id": str(run.user.id), "dry_run": True})]
    assert run.fakes.order == ["reconcile_supplier_invoice_vouchers"]

  async def test_an_empty_body_is_a_real_run(self, run: Migration) -> None:
    assert json_of(await run.reconcile())["dryRun"] is False

  async def test_with_a_consent_runs_all_three_passes(self, run: Migration) -> None:
    consent_id = await run.connected("fortnox")
    body = json_of(await run.reconcile(consentId=consent_id, dryRun=True))
    assert body == {"success": True, "dryRun": True, "result": PAYMENT_RESULT, "registrationLinks": LINK_RESULT, "paymentRefresh": REFRESH_RESULT}
    sent = {"company_id": str(run.company), "consent_id": consent_id, "dry_run": True}
    assert run.fakes.relink_registration_vouchers.calls == [((), sent)]
    assert run.fakes.refresh_migrated_supplier_payment_state.calls == [((), {**sent, "exclude_invoice_ids": []})]

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_refreshes_before_a_link_makes_the_row_ineligible(self, run: Migration, dry_run: bool) -> None:
    await run.reconcile(consentId=await run.connected("fortnox"), dryRun=dry_run)
    assert run.fakes.order == ["reconcile_supplier_invoice_vouchers", "refresh_migrated_supplier_payment_state", "relink_registration_vouchers"]

  async def test_does_not_also_refresh_an_invoice_the_plan_already_links(self, run: Migration) -> None:
    run.fakes.reconcile_supplier_invoice_vouchers.answer = {**PAYMENT_RESULT, "links": [{"supplier_invoice_id": "si-paid"}]}
    await run.reconcile(consentId=await run.connected("fortnox"), dryRun=True)
    assert run.fakes.refresh_migrated_supplier_payment_state.calls[0][1]["exclude_invoice_ids"] == ["si-paid"]

  async def test_a_foreign_consent_is_a_404_before_any_write(self, run: Migration) -> None:
    other = await make_company(run.session, run.user, active=False)
    response = await run.reconcile(consentId=await insert_consent(run.session, other))
    assert (response.status_code, error_of(response)["code"]) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert run.fakes.order == []

  async def test_keeps_the_payment_result_when_the_relink_fails(self, run: Migration) -> None:
    run.fakes.relink_registration_vouchers.answer = provider_client.ConsentNotFoundError()
    response = await run.reconcile(consentId=await run.connected("fortnox"))
    assert response.status_code == 200
    assert json_of(response) == {
      "success": True,
      "dryRun": False,
      "result": PAYMENT_RESULT,
      "registrationLinks": None,
      "registrationLinksError": {"code": "PROVIDER_CONSENT_NOT_FOUND"},
      "paymentRefresh": REFRESH_RESULT,
    }

  async def test_an_unknown_relink_error_leaks_nothing(self, run: Migration) -> None:
    run.fakes.relink_registration_vouchers.answer = RuntimeError("socket hang up at 10.0.0.1")
    body = json_of(await run.reconcile(consentId=await run.connected("fortnox")))
    assert body["registrationLinksError"] == {"code": "PROVIDER_MIGRATE_FAILED"}
    assert "10.0.0.1" not in json.dumps(body)

  async def test_a_failed_refresh_leaves_registration_unlinked(self, run: Migration) -> None:
    run.fakes.refresh_migrated_supplier_payment_state.answer = RuntimeError("socket hang up at 10.0.0.1")
    response = await run.reconcile(consentId=await run.connected("fortnox"))
    failed = {"code": "PROVIDER_MIGRATE_FAILED"}
    assert response.status_code == 200
    assert json_of(response) == {
      "success": True,
      "dryRun": False,
      "result": PAYMENT_RESULT,
      "registrationLinks": None,
      "registrationLinksError": failed,
      "paymentRefresh": None,
      "paymentRefreshError": failed,
    }
    assert not run.fakes.relink_registration_vouchers.calls


class TestReconcilePersistence:
  """Each pass of a real run is saved before the next one starts, on a session whose commits and rollbacks are real (a
  savepoint each)."""

  @pytest_asyncio.fixture(autouse=True)
  async def _own_session(self, run: Migration) -> AsyncIterator[None]:
    run.fakes.patch(bulk_reconcile, "reconcile_supplier_invoice_vouchers", PAYMENT_RESULT)
    run.fakes.patch(refresh_migrated_payment_state, "refresh_migrated_supplier_payment_state", REFRESH_RESULT)
    run.fakes.patch(relink_registration_vouchers, "relink_registration_vouchers", LINK_RESULT)
    async with own_sessions(run.session)() as session:
      run.session = session
      run.ctx = context(session, user_id=run.user.id, company_id=run.company)
      yield

  def _writes(self, run: Migration, filename: str, answer: Any, *, then: str = "SELECT 1") -> Any:
    async def write(*_: Any, **__: Any) -> Any:
      await run.imported(filename=filename)
      await run.session.execute(text(then))
      if isinstance(answer, Exception):
        raise answer
      return answer

    return write

  async def _kept(self, run: Migration) -> set[str]:
    """What is still there once whatever the route left uncommitted is gone."""
    await run.session.rollback()
    rows = await run.session.execute(text("SELECT filename FROM sie_imports WHERE company_id = :c"), {"c": run.company})
    return set(rows.scalars())

  async def test_a_database_error_in_the_refresh_keeps_the_payment_links(self, run: Migration) -> None:
    run.fakes.reconcile_supplier_invoice_vouchers.answer = self._writes(run, "links", PAYMENT_RESULT)
    run.fakes.refresh_migrated_supplier_payment_state.answer = self._writes(run, "refresh", None, then="SELECT 1 / 0")
    body = json_of(await run.reconcile(consentId=await run.connected("fortnox")))
    assert (body["result"], body["paymentRefreshError"]) == (PAYMENT_RESULT, {"code": "PROVIDER_MIGRATE_FAILED"})
    assert (await run.session.execute(text("SELECT 1"))).scalar_one() == 1
    assert await self._kept(run) == {"links"}

  async def test_a_database_error_in_the_relink_keeps_the_links_and_the_refresh(self, run: Migration) -> None:
    run.fakes.reconcile_supplier_invoice_vouchers.answer = self._writes(run, "links", PAYMENT_RESULT)
    run.fakes.refresh_migrated_supplier_payment_state.answer = self._writes(run, "refresh", REFRESH_RESULT)
    run.fakes.relink_registration_vouchers.answer = self._writes(run, "relink", None, then="SELECT 1 / 0")
    body = json_of(await run.reconcile(consentId=await run.connected("fortnox")))
    assert (body["paymentRefresh"], body["registrationLinksError"]) == (REFRESH_RESULT, {"code": "PROVIDER_MIGRATE_FAILED"})
    assert (await run.session.execute(text("SELECT 1"))).scalar_one() == 1
    assert await self._kept(run) == {"links", "refresh"}

  async def test_a_provider_error_keeps_what_the_pass_already_wrote(self, run: Migration) -> None:
    run.fakes.refresh_migrated_supplier_payment_state.answer = self._writes(run, "refresh", RuntimeError("socket hang up"))
    await run.reconcile(consentId=await run.connected("fortnox"))
    assert await self._kept(run) == {"refresh"}


class TestBokioSupplierCompletion:
  @pytest.fixture(autouse=True)
  def _completion(self, run: Migration) -> None:
    run.fakes.patch(complete_bokio_supplier_invoices, "complete_bokio_supplier_invoices", {"dryRun": True})

  async def test_rejects_another_providers_consent(self, run: Migration) -> None:
    response = await run.reconcile(completeBokioSupplierInvoices=True, consentId=await run.connected("fortnox"))
    assert response.status_code == 400
    assert not run.fakes.complete_bokio_supplier_invoices.calls

  async def test_requires_a_consent_and_a_boolean_flag(self, run: Migration) -> None:
    assert (await run.reconcile(completeBokioSupplierInvoices=True)).status_code == 400
    assert (await run.reconcile(completeBokioSupplierInvoices="yes", consentId=await run.connected("bokio"))).status_code == 400
    assert not run.fakes.complete_bokio_supplier_invoices.calls

  @pytest.mark.parametrize(("sent", "dry_run"), [({}, True), ({"dryRun": False}, False)])
  async def test_previews_unless_a_live_run_is_asked_for(self, run: Migration, sent: dict[str, bool], dry_run: bool) -> None:
    response = await run.reconcile(completeBokioSupplierInvoices=True, consentId=await run.connected("bokio"), **sent)
    assert json_of(response) == {"success": True, "dryRun": dry_run, "supplierCompletion": {"dryRun": True}}
    options = run.fakes.complete_bokio_supplier_invoices.calls[0][1]
    assert (options["dry_run"], options["start"]) == (dry_run, not dry_run)
