"""POST /import-documents of the arcim-migration integration, reached through the route with the sweep itself replaced
(import-documents-route.test.ts's 37 cases come with import_export.api.03): enough that the route is not untested here."""

import pytest
from api.migration_providers import import_documents as sweep
from api.migration_providers.document_routes import import_documents
from api.tests.import_export.arcim import Fakes, context, json_of, make_request
from sqlalchemy.ext.asyncio import AsyncSession

URL = "https://api.example.test/extensions/ext/arcim-migration/import-documents"
RESULT = {
  "provider": "bokio",
  "dryRun": False,
  "complete": True,
  "total": 3,
  "scanned": 3,
  "linked": 2,
  "skipped": 1,
  "unmatched": 0,
  "failed": 0,
  "locked": 0,
  "partial": False,
  "lockedPeriods": [],
  "unmatchedSamples": [],
  "unreachableSources": [],
  "nextCursor": None,
}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(sweep, "import_provider_documents", RESULT)
  return fakes


@pytest.mark.asyncio
class TestImportDocuments:
  async def test_needs_a_consent(self, session: AsyncSession, fakes: Fakes) -> None:
    response = await import_documents(make_request(URL, method="POST", body={}), context(session))
    assert response.status_code == 400
    assert not fakes.import_provider_documents.calls

  async def test_answers_the_slice_and_keeps_the_run(self, session: AsyncSession, fakes: Fakes) -> None:
    ctx = context(session)
    response = await import_documents(make_request(URL, method="POST", body={"consentId": "consent-1"}), ctx)
    body = json_of(response)
    assert ctx.log.of("warn") == []
    kept = await ctx.settings.get("document_import_run")
    assert (body["success"], body["dryRun"], body["result"]["linked"]) == (True, False, 2)
    assert (kept["linked"], kept["complete"]) == (2, True)
    assert body["result"]["run"] == kept["startedAt"]

  async def test_a_preview_keeps_nothing(self, session: AsyncSession, fakes: Fakes) -> None:
    ctx = context(session)
    response = await import_documents(make_request(URL, method="POST", body={"consentId": "consent-1", "dryRun": True}), ctx)
    assert json_of(response)["dryRun"] is True
    assert fakes.import_provider_documents.calls[0][1]["dry_run"] is True
    assert await ctx.settings.get("document_import_run") is None

  async def test_an_unexpected_failure_is_the_routes_own_code(self, session: AsyncSession, fakes: Fakes) -> None:
    fakes.import_provider_documents.answer = RuntimeError("socket hang up")
    response = await import_documents(make_request(URL, method="POST", body={"consentId": "consent-1"}), context(session))
    assert response.status_code >= 500
    assert json_of(response)["error"]["code"].startswith("PROVIDER_IMPORT_DOCUMENTS")
