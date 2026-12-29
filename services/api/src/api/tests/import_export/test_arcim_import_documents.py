"""Port of src/extensions/general/arcim-migration/__tests__/import-documents-route.test.ts: POST /import-documents with the
sweep replaced, and POST /submit-token's error mapping. The sweep itself has its suites in test_underlag_*.py."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from api.migration_providers import connect_routes, provider_client
from api.migration_providers import import_documents as sweep
from api.migration_providers.document_routes import import_documents
from api.migration_providers.import_documents import FortnoxDocumentScopesRequiredError, ProviderConnectionRefusedError
from api.migration_providers.provider_client import ProviderTokenInvalidError, TokenInvalidKind
from api.migration_providers.provider_errors import ProviderCallError
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import Fake, Fakes, Settings, context, insert_sie_import, json_of, make_request
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "https://api.example.test/extensions/ext/arcim-migration"
RUN_KEY = "document_import_run"
EXPIRED = ProviderConnectionRefusedError("fortnox", "PROVIDER_AUTH_EXPIRED", 401)


def slice_of(**some: Any) -> dict[str, Any]:
  return {
    "provider": "fortnox",
    "scanned": 200,
    "linked": 60,
    "skipped": 0,
    "unmatched": 140,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "dryRun": False,
    "unmatchedSamples": [],
    "total": 17219,
    "partial": True,
    "nextCursor": "file-2940",
    "unreachableSources": [],
    **some,
  }


def minutes_ago(minutes: float) -> str:
  return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class SpiedSettings(Settings):
  def __init__(self, run: Any = None) -> None:
    super().__init__()
    self.run, self.gets, self.sets = run, 0, []
    self.fails = False

  sets: list[tuple[str, Any]]

  async def get(self, key: str = "settings") -> Any:
    self.gets += 1
    return self.run

  async def set(self, key: str, value: Any) -> None:
    self.sets.append((key, value))
    if self.fails:
      raise RuntimeError("extension_data set failed")


class Route:
  def __init__(self, ctx: Any, fakes: Fakes) -> None:
    self.ctx, self.fakes = ctx, fakes
    self.keep(None)

  def keep(self, run: Any) -> None:
    """What the company's kept run is before the request."""
    self.ctx.settings = SpiedSettings(run)

  @property
  def settings(self) -> SpiedSettings:
    return self.ctx.settings

  @property
  def saved(self) -> dict[str, Any]:
    [(key, value)] = self.settings.sets
    assert key == RUN_KEY
    return value

  @property
  def sweep(self) -> Fake:
    return self.fakes.import_provider_documents

  @property
  def asked(self) -> dict[str, Any]:
    """The options of the latest sweep."""
    return self.sweep.calls[-1][1]

  async def post(self, **body: Any) -> tuple[int, Any]:
    response = await import_documents(make_request(f"{BASE}/import-documents", method="POST", body={"consentId": "consent-1", **body}), self.ctx)
    return response.status_code, json_of(response)


@pytest_asyncio.fixture
async def route(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Route:
  fakes = Fakes(monkeypatch)
  fakes.patch(sweep, "import_provider_documents", slice_of())
  # The run's connection, accepted a day before the kept run started.
  fakes.patch(provider_client, "list_consents", [{"id": "consent-1", "provider": "fortnox", "status": 1, "createdAt": minutes_ago(48 * 60)}])
  monkeypatch.setattr(settings, "FORTNOX_DOCUMENT_SCOPES_APPROVED", "false")
  return Route(context(session, user_id=user.id, company_id=await make_company(session, user)), fakes)


class TestRequest:
  async def test_needs_a_consent(self, route: Route) -> None:
    assert (await route.post(consentId=None))[0] == 400
    assert not route.sweep.calls

  async def test_passes_discovery_through_with_the_years_to_reopen(self, route: Route) -> None:
    pdfs = {"scanned": 2, "linked": 1, "invoiceOnly": 1, "skipped": 0, "locked": 0, "failed": 0, "refused": 0}
    route.sweep.answer = slice_of(scanned=4, linked=3, unmatched=1, locked=2, lockedPeriods=["2024"], dryRun=True, customerInvoicePdfs=pdfs)
    status, body = await route.post(dryRun=True)
    assert (status, body["success"], body["dryRun"]) == (200, True, True)
    result = body["result"]
    assert (result["scanned"], result["locked"], result["lockedPeriods"], result["customerInvoicePdfs"]) == (4, 2, ["2024"], pdfs)
    assert (route.asked["company_id"], route.asked["consent_id"], route.asked["dry_run"]) == (route.ctx.company_id, "consent-1", True)

  async def test_passes_a_string_cursor_and_restarts_for_anything_else(self, route: Route) -> None:
    route.sweep.answer = slice_of(nextCursor="file-18")
    status, body = await route.post(cursor="file-17")
    assert (status, body["result"]["partial"], body["result"]["nextCursor"]) == (200, True, "file-18")
    assert (route.asked["dry_run"], route.asked["cursor"]) == (False, "file-17")
    await route.post(cursor=17)
    assert route.asked["cursor"] is None

  async def test_asks_for_a_reconnect_only_once_the_connect_request_carries_the_scopes(self, route: Route, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FORTNOX_DOCUMENT_SCOPES_APPROVED", "true")
    route.sweep.answer = FortnoxDocumentScopesRequiredError()
    status, body = await route.post()
    assert (status, body["error"]["code"]) == (403, "PROVIDER_DOCUMENT_SCOPES_REQUIRED")
    assert "Koppla om Fortnox" in body["error"]["message"]
    assert "Reconnect Fortnox" in body["error"]["message_en"]

  async def test_says_the_permission_is_missing_on_our_side_while_unapproved(self, route: Route) -> None:
    route.sweep.answer = FortnoxDocumentScopesRequiredError()
    status, body = await route.post()
    assert (status, body["error"]["code"]) == (403, "PROVIDER_DOCUMENT_SCOPES_UNAVAILABLE")
    assert "Koppla om Fortnox" not in body["error"]["message"]
    assert "Att koppla om hjälper inte" in body["error"]["message"]
    assert "Reconnecting will not help" in body["error"]["message_en"]

  async def test_an_unexpected_failure_is_the_routes_own_code(self, route: Route) -> None:
    route.sweep.answer = RuntimeError("socket hang up")
    status, body = await route.post()
    assert (status, body["error"]["code"]) == (500, "PROVIDER_IMPORT_DOCUMENTS_FAILED")


class TestKeepsTheRunOutcome:
  """crm#1410."""

  REAL = slice_of(scanned=40, linked=39, unmatched=1, total=3003, nextCursor="file-40")

  async def test_stores_the_summary_the_connection_and_the_tab_as_driver(self, route: Route) -> None:
    route.sweep.answer = self.REAL
    status, body = await route.post()
    assert status == 200
    expected = {"provider": "fortnox", "scanned": 40, "linked": 39, "total": 3003, "complete": False, "nextCursor": "file-40"}
    assert expected.items() <= route.saved.items()
    assert (route.saved["driver"], route.saved["consentId"]) == ("browser", "consent-1")
    assert body["result"]["run"] == route.saved["startedAt"]

  async def test_stores_nothing_for_discovery(self, route: Route) -> None:
    route.sweep.answer = {**self.REAL, "dryRun": True}
    await route.post(dryRun=True)
    assert route.settings.sets == []

  async def test_answers_the_slice_even_when_the_summary_cannot_be_stored(self, route: Route) -> None:
    route.sweep.answer = self.REAL
    route.settings.fails = True
    status, body = await route.post()
    assert (status, body["success"], body["result"]["linked"]) == (200, True, 39)


def kept(**some: Any) -> dict[str, Any]:
  return {
    "provider": "fortnox",
    "startedAt": minutes_ago(24 * 60),
    "updatedAt": minutes_ago(1),
    "complete": False,
    "total": 17219,
    "scanned": 7740,
    "linked": 1962,
    "skipped": 2,
    "unmatched": 5776,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "unmatchedSamples": [],
    "unreachableSources": [],
    "nextCursor": "file-7740",
    "needsReconnect": False,
    "driver": "server",
    "consentId": "consent-1",
    **some,
  }


class TestWhileTheServerCarriesTheRun:
  """crm#1581."""

  FRESH = slice_of(scanned=300, linked=90, unmatched=210, nextCursor="file-300")

  @staticmethod
  def lease() -> dict[str, str]:
    return {"owner": "worker-1", "until": minutes_ago(-5)}

  async def test_tells_the_tab_the_run_goes_on_without_it(self, route: Route) -> None:
    route.keep(kept())
    status, body = await route.post()
    assert (status, body["error"]["code"]) == (409, "PROVIDER_IMPORT_DOCUMENTS_RUNNING_ON_SERVER")
    assert not route.sweep.calls
    assert route.settings.sets == []

  async def test_does_the_same_while_a_worker_holds_the_run(self, route: Route) -> None:
    route.keep(kept(driver="browser", updatedAt=minutes_ago(30), lease=self.lease()))
    assert (await route.post())[0] == 409
    assert not route.sweep.calls

  async def test_a_request_on_a_newer_connection_starts_a_run_of_its_own(self, route: Route) -> None:
    route.fakes.list_consents.answer = [{"id": "consent-2", "provider": "fortnox", "status": 1, "createdAt": minutes_ago(60)}]
    route.sweep.answer = self.FRESH
    stored = kept(lease=self.lease())
    route.keep(stored)
    assert (await route.post(consentId="consent-2"))[0] == 200
    assert (route.asked["consent_id"], route.asked["cursor"]) == ("consent-2", None)
    # The new run replaces the summary, and with it the worker's hold.
    assert {"scanned": 300, "nextCursor": "file-300", "driver": "browser", "consentId": "consent-2"}.items() <= route.saved.items()
    assert route.saved["startedAt"] != stored["startedAt"]
    assert "lease" not in route.saved

  async def test_a_request_after_a_newer_ledger_import_starts_a_run_of_its_own(self, route: Route, session: AsyncSession, user: User) -> None:
    route.sweep.answer = self.FRESH
    stored = kept()
    route.keep(stored)
    await insert_sie_import(session, route.ctx.company_id, user.id, imported_at=datetime.now(UTC) - timedelta(hours=1))
    assert (await route.post())[0] == 200
    assert route.saved["startedAt"] != stored["startedAt"]

  async def test_keeps_the_hold_when_the_facts_cannot_be_read(self, route: Route) -> None:
    route.fakes.list_consents.answer = RuntimeError("provider_consents unavailable")
    route.keep(kept())
    assert (await route.post())[0] == 409
    assert not route.sweep.calls

  async def test_still_answers_discovery(self, route: Route) -> None:
    route.sweep.answer = slice_of(dryRun=True, partial=False)
    route.keep(kept())
    assert (await route.post(dryRun=True))[0] == 200
    assert route.asked["dry_run"] is True

  async def test_lets_the_tab_drive_a_run_the_server_went_quiet_on(self, route: Route) -> None:
    route.keep(kept(updatedAt=minutes_ago(30)))
    assert (await route.post())[0] == 200
    assert len(route.sweep.calls) == 1

  async def test_hands_a_quiet_run_back_to_its_own_tab_at_the_servers_point(self, route: Route) -> None:
    stored = kept(updatedAt=minutes_ago(30))
    route.keep(stored)
    route.sweep.answer = slice_of(nextCursor="file-7940")
    assert (await route.post(cursor="file-2740", run=stored["startedAt"]))[0] == 200
    assert (route.asked["cursor"], route.asked["saved_run"]["nextCursor"]) == ("file-2740", "file-7740")
    expected = {"startedAt": stored["startedAt"], "scanned": 7940, "nextCursor": "file-7940", "driver": "browser"}
    assert expected.items() <= route.saved.items()


class TestContinuesFromTheSavedPoint:
  """crm#1581: the server folded the slice that reached file-2740, but the laptop slept before the tab got that answer. The
  tab still holds the cursor before it and retries, with the run id its earlier answers carried."""

  SAVED = kept(
    startedAt="2026-10-31T10:37:18Z", updatedAt="2026-10-31T11:10:08Z", scanned=2740, linked=762, unmatched=1976, nextCursor="file-2740", driver=None
  )

  @pytest.fixture(autouse=True)
  def _saved(self, route: Route) -> None:
    route.keep({key: value for key, value in self.SAVED.items() if key not in ("driver", "consentId")})

  async def test_runs_the_retried_slice_from_the_saved_point(self, route: Route) -> None:
    status, body = await route.post(cursor="file-2540", run=self.SAVED["startedAt"])
    assert status == 200
    assert (route.asked["cursor"], route.asked["saved_run"]["nextCursor"]) == ("file-2540", "file-2740")
    expected = {"startedAt": self.SAVED["startedAt"], "scanned": 2940, "linked": 822, "nextCursor": "file-2940"}
    assert expected.items() <= route.saved.items()
    assert body["result"]["run"] == self.SAVED["startedAt"]

  async def test_leaves_a_newer_run_alone_for_a_tab_on_an_older_one(self, route: Route) -> None:
    route.sweep.answer = slice_of(nextCursor="file-9200")
    _, body = await route.post(cursor="file-9000", run="2026-10-30T08:00:00Z")
    assert (route.asked["cursor"], route.asked["saved_run"]) == ("file-9000", None)
    assert route.settings.sets == []
    assert body["result"]["run"] == "2026-10-30T08:00:00Z"

  async def test_keeps_the_exact_cursor_rule_for_a_tab_without_a_run_id(self, route: Route) -> None:
    await route.post(cursor="file-2540")
    assert (route.asked["cursor"], route.asked["saved_run"]) == ("file-2540", None)
    assert route.settings.sets == []
    # Its slice from exactly the saved point still joins.
    await route.post(cursor="file-2740")
    assert route.saved["scanned"] == 2940
    assert (route.asked["cursor"], route.asked["saved_run"]) == ("file-2740", None)
    # Each slice reads the run twice: whether the server drives it, and the fold.
    assert route.settings.gets == 4

  async def test_marks_the_run_for_a_reconnect_even_when_the_cursor_is_behind(self, route: Route) -> None:
    route.sweep.answer = EXPIRED
    assert (await route.post(cursor="file-2540", run=self.SAVED["startedAt"]))[0] == 401
    assert {"needsReconnect": True, "scanned": 2740, "nextCursor": "file-2740"}.items() <= route.saved.items()

  async def test_discovery_never_reads_the_run_and_a_new_run_does_not_continue_it(self, route: Route) -> None:
    route.sweep.once = [slice_of(dryRun=True, partial=False, nextCursor=None)]
    await route.post(dryRun=True)
    assert route.settings.gets == 0
    _, body = await route.post()
    assert route.settings.gets == 2
    assert (route.asked["cursor"], route.asked["saved_run"]) == (None, None)
    assert isinstance(body["result"]["run"], str)
    assert body["result"]["run"] != self.SAVED["startedAt"]


class TestRefusedConnection:
  """Stops once on a refused connection (B11)."""

  @pytest.fixture(autouse=True)
  def _running(self, route: Route) -> None:
    run = kept(startedAt="2026-10-22T17:30:00Z", updatedAt="2026-10-22T17:49:00Z", total=4610, scanned=1200, linked=1190, nextCursor="file-1200")
    route.keep({key: value for key, value in run.items() if key not in ("driver", "consentId", "needsReconnect")})

  async def test_answers_a_dead_token_with_a_reconnect_and_warns_once(self, route: Route) -> None:
    route.sweep.answer = EXPIRED
    status, body = await route.post(cursor="file-1200")
    # A 4xx: the page offers the reconnect instead of retrying the slice.
    assert (status, body["error"]["code"]) == (401, "PROVIDER_AUTH_EXPIRED")
    assert {"needsReconnect": True, "scanned": 1200, "nextCursor": "file-1200"}.items() <= route.saved.items()
    assert (len(route.ctx.log.of("warn")), route.ctx.log.of("error")) == (1, [])

  async def test_answers_a_grant_the_refresh_was_refused_the_same_way(self, route: Route) -> None:
    route.sweep.answer = ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "refresh refused", provider_code="invalid_grant")
    assert (await route.post())[0] == 401
    assert {"provider": "fortnox", "scanned": 0, "complete": False, "needsReconnect": True}.items() <= route.saved.items()

  async def test_names_a_bokio_token_without_the_right(self, route: Route) -> None:
    route.keep(None)
    route.sweep.answer = ProviderConnectionRefusedError("bokio", "PROVIDER_RESOURCE_FORBIDDEN", 403)
    status, body = await route.post()
    assert (status, body["error"]["code"]) == (403, "PROVIDER_RESOURCE_FORBIDDEN")
    assert (route.saved["provider"], route.saved["needsReconnect"]) == ("bokio", True)

  async def test_marks_the_run_when_the_files_need_scopes_a_reconnect_grants(self, route: Route, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FORTNOX_DOCUMENT_SCOPES_APPROVED", "true")
    route.sweep.answer = FortnoxDocumentScopesRequiredError()
    assert (await route.post(cursor="file-1200"))[0] == 403
    assert route.saved["needsReconnect"] is True
    assert route.ctx.log.of("error") == []

  async def test_keeps_discovery_out_of_the_run_summary(self, route: Route) -> None:
    route.sweep.answer = EXPIRED
    assert (await route.post(dryRun=True))[0] == 401
    assert route.settings.sets == []

  async def test_answers_a_transient_refresh_failure_with_a_5xx(self, route: Route) -> None:
    route.sweep.answer = ProviderCallError("PROVIDER_UPSTREAM_ERROR", "fortnox", "refresh 503", status=503)
    assert (await route.post(cursor="file-1200"))[0] >= 500
    assert route.settings.sets == []


BOKIO_COMPANY = "9b408943-7a1e-47ac-85a7-ac52b2c210d3"


async def submit(**body: Any) -> tuple[int, Any]:
  request = make_request(f"{BASE}/submit-token", method="POST", body={"consentId": "consent-1", **body})
  response = await connect_routes.submit_token(request, context())
  return response.status_code, json_of(response)


class TestSubmitToken:
  @pytest.fixture(autouse=True)
  def submitted(self, monkeypatch: pytest.MonkeyPatch) -> Fake:
    return Fakes(monkeypatch).patch(provider_client, "submit_provider_token", {"success": True, "consentId": "consent-1"})

  @pytest.mark.parametrize(
    ("kind", "code", "says", "never_says", "says_en"),
    [
      ("credentials", "PROVIDER_TOKEN_INVALID", "avvisade autentiseringen", None, "rejected the authentication"),
      ("company-not-found", "BOKIO_COMPANY_NOT_FOUND", "företags-ID", None, "company ID"),
      # A company id without a GUID used to read "Försök igen", five times for one user.
      ("company-id-invalid", "BOKIO_COMPANY_ID_INVALID", "webbadressen", "Försök igen", "address bar"),
      ("plan-no-api", "BOKIO_PLAN_NO_API", "Plus, Premium och Business", "avvisade autentiseringen", "Plus, Premium and Business"),
      ("integration-not-activated", "BL_INTEGRATION_NOT_ACTIVATED", "Aktivera integrationen", "avvisade autentiseringen", "Activate the integration"),
      ("company-key-not-found", "BL_COMPANY_KEY_NOT_FOUND", "hittade inget företag", None, "found no company"),
    ],
  )
  async def test_each_verdict_says_what_to_fix(
    self, submitted: Fake, kind: TokenInvalidKind, code: str, says: str, never_says: str | None, says_en: str
  ) -> None:
    submitted.answer = ProviderTokenInvalidError("refused", kind)
    status, body = await submit(provider="bokio", apiToken="not-a-real-token", companyId=BOKIO_COMPANY)
    error = body["error"]
    assert (status, error["code"]) == (422, code)
    assert says in error["message"]
    assert never_says is None or never_says not in error["message"]
    assert says_en in error["message_en"]

  async def test_keeps_an_unclassified_failure_generic(self, submitted: Fake) -> None:
    submitted.answer = RuntimeError("Bokio company-information response is missing companyInformation")
    status, body = await submit(provider="bokio", apiToken="not-a-real-token", companyId=BOKIO_COMPANY)
    assert (status, body["error"]["code"]) == (500, "PROVIDER_TOKEN_SUBMIT_FAILED")
    assert "kontrollera integrationsuppgifterna" in body["error"]["message"]
    assert "verify the integration details" in body["error"]["message_en"]

  async def test_connects_bjorn_lunden_with_the_company_key_alone(self, submitted: Fake) -> None:
    key = "1f0e2d3c-4b5a-4968-8776-655443322110"
    assert (await submit(provider="bjornlunden", apiToken="", companyId=key))[0] == 200
    assert submitted.args == [("consent-1", "bjornlunden", "client_credentials", key, "company-1")]

  @pytest.mark.parametrize(
    ("credentials", "code"),
    [({"provider": "bjornlunden"}, "PROVIDER_COMPANY_ID_REQUIRED"), ({"provider": "bokio", "companyId": BOKIO_COMPANY}, "PROVIDER_TOKEN_REQUIRED")],
  )
  async def test_refuses_missing_credentials_before_calling_the_provider(self, submitted: Fake, credentials: dict[str, str], code: str) -> None:
    status, body = await submit(**credentials)
    assert (status, body["error"]["code"]) == (400, code)
    assert not submitted.calls
