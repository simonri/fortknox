"""Ports of src/extensions/general/arcim-migration/__tests__/: preview-sie-errors.test.ts (9), preview-provider-errors.test.ts
(2), fiscal-year-scope.test.ts (14), provider-sie-server-side.test.ts (10), source-vat-codes.test.ts (3),
import-sie-refusal.test.ts (13), import-sie-validation-reason.test.ts (3), import-sie-mojibake-tripwire.test.ts (3),
import-sie-no-direct-savemappings.test.ts (2), sie-data-class9.test.ts (3) and
sie-data-source-system-accounts.test.ts (3): GET /preview, GET /sie-data and POST /import-sie.

The provider's answers and the job submission are replaced, as in the TS; the consents, the imports, the stored files
and the class 9 mapping rows are real. The mapping suggestions are a later chunk's and faked while they are a stub
(sie_fakes); the two suites that are about those rules wait for them (needs_stub)."""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.file_storage import file_storage
from api.common.user_facing import user_facing
from api.migration_providers import import_assets, provider_client, sie_fetcher, sie_routes
from api.migration_providers.provider_errors import FortnoxApiError
from api.migration_providers.sie_fetcher import MAX_SELECTED_FISCAL_YEARS, FiscalYearSelectionError
from api.models.user import User
from api.sie import intake, service
from api.sie.import_jobs import SIEJobDatabaseError, SIEJobValidationError, job_database_error
from api.sie.live_corrections import LiveCorrection, live_correction_sentence
from api.tests.import_export import sie_fakes
from api.tests.import_export.arcim import Fakes, LogSpy, ProviderApiError, context, insert_consent, insert_sie_import, json_of, make_request, text_of
from api.tests.import_export.arcim import visma_module_refusal as module_refusal
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

MIGRATION = "https://api.example.test/extensions/ext/arcim-migration"
CY = datetime.now(UTC).year
REAL_SUBMIT = service.submit_sie_job


def sie(year: int, vouchers: int = 0, *, accounts: str = "", end: str | None = None, start: str | None = None, description: str = "Faktura") -> str:
  lines = ["#FLAGGA 0", "#SIETYP 4", '#FNAMN "Bolaget AB"', f"#RAR 0 {start or f'{year}0101'} {end or f'{year}1231'}", '#KONTO 1930 "Företagskonto"']
  lines += [accounts] if accounts else ['#KONTO 3001 "Försäljning tjänster"']
  for i in range(1, vouchers + 1):
    lines += [f'#VER A {i} {year}0115 "{description} {i}"', "{", "#TRANS 1930 {} 1250.00", "#TRANS 3001 {} -1250.00", "}"]
  return "\n".join(lines) + "\n"


def source_year(year: int, **values: Any) -> dict[str, Any]:
  return {"year": year, "fromDate": f"{year}-01-01", "toDate": f"{year}-12-31", "inDefaultSelection": True, **values}


CURRENT_YEAR = source_year(CY)
BROKEN_FIRST_YEAR = source_year(CY - 4, fromDate=f"{CY - 4}-09-01", toDate=f"{CY - 3}-12-31", inDefaultSelection=False)


def fetched(*files: tuple[int, str], source: Any = (), failed: Any = (), omitted: Any = ()) -> dict[str, Any]:
  return {
    "files": [{"fiscalYear": year, "rawContent": content} for year, content in files],
    "sourceYears": list(source),
    "failedYears": list(failed),
    "omittedYears": list(omitted),
  }


class Sie:
  def __init__(self, session: AsyncSession, user: User, company: UUID, fakes: Fakes) -> None:
    self.session, self.user, self.company, self.fakes = session, user, company, fakes
    self.ctx = context(session, user_id=user.id, company_id=company)
    self.consent_id = ""

  @property
  def log(self) -> LogSpy:
    return cast(LogSpy, self.ctx.log)

  async def connect(self, provider: str) -> None:
    self.consent_id = await insert_consent(self.session, self.company, provider=provider)
    self.fakes.resolve_consent.answer = {"consent": {"provider": provider}, "accessToken": "tok"}

  async def get(self, handler: Callable[..., Any], **params: str) -> Response:
    response: Response = await handler(make_request(f"{MIGRATION}/x", params={"consentId": self.consent_id, **params}), self.ctx)
    return response

  async def preview(self) -> dict[str, Any]:
    response = await self.get(sie_routes.preview)
    assert response.status_code == 200, text_of(response)
    return cast(dict[str, Any], json_of(response))

  async def sie_data(self, years: str | None = None) -> dict[str, Any]:
    response = await self.get(sie_routes.sie_data, **({"years": years} if years else {}))
    assert response.status_code == 200, text_of(response)
    return cast(dict[str, Any], json_of(response))

  async def import_sie(self, **body: Any) -> Response:
    return await sie_routes.import_sie(make_request(f"{MIGRATION}/import-sie", method="POST", body=body), self.ctx)

  def path(self, name: str = "0f8fad5b-d9cb-469f-a165-70867728950e", company: UUID | None = None) -> str:
    return f"{company or self.company}/sie-intake/{name}.se"

  async def stored(self, content: str, path: str | None = None) -> str:
    path = path or self.path()
    await file_storage().put(f"sie-files/{path}", content.encode(), "text/plain")
    return path


@pytest_asyncio.fixture
async def kit(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Sie:
  sie_fakes.install(monkeypatch)
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent")
  fakes.patch(provider_client, "fetch_company_info_direct")
  fakes.patch(provider_client, "fetch_accounting_accounts_direct", [])
  fakes.patch(sie_fetcher, "fetch_provider_sie_files", fetched((CY, sie(CY)), source=[BROKEN_FIRST_YEAR, CURRENT_YEAR], omitted=[BROKEN_FIRST_YEAR]))
  fakes.patch(import_assets, "fetch_fortnox_asset_preview")
  fakes.patch(service, "submit_sie_job", {"id": "job-1", "job_state": "queued"})
  monkeypatch.setattr(service, "run_sie_worker_after_commit", lambda _id: None)
  kit = Sie(session, user, company, fakes)
  await kit.connect("fortnox")
  return kit


def fortnox_error(status: int, code: int | None = None, message: str = "Fortnox svarar nej") -> FortnoxApiError:
  body = "" if code is None else f'{{"ErrorInformation":{{"error":1,"message":"{message}","code":{code}}}}}'
  return FortnoxApiError(f"Fortnox API error: {status}", status, body)


class TestPreviewSieErrors:
  """crm#1118: a failed SIE fetch says why."""

  def logged_class(self, log: LogSpy) -> str | None:
    """The line that names the class of a failed fetch, whichever path failed."""
    for args in log.of("info"):
      if match := re.match(r"SIE export failed \((\w+)\):", str(args[0])):
        return match[1]
    return None

  @pytest.mark.parametrize(
    ("error", "expected"),
    [
      (fortnox_error(401), {"code": "PROVIDER_AUTH_EXPIRED"}),
      (fortnox_error(403, 2000663, "Har inte behörighet för scope."), {"code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "permission"}),
      (fortnox_error(400, 2001101, "Det finns ingen aktiv licens för önskat scope."), {"code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "license"}),
      (fortnox_error(400, 2001103, "Api-licens saknas."), {"code": "PROVIDER_LICENSE_MISSING"}),
      (fortnox_error(429), {"code": "PROVIDER_RATE_LIMITED"}),
      (fortnox_error(503), {"code": "PROVIDER_UPSTREAM_ERROR"}),
      ("connect", {"code": "PROVIDER_UNREACHABLE"}),
      ("timeout", {"code": "PROVIDER_TIMEOUT"}),
    ],
  )
  async def test_names_the_failure_and_still_answers(self, kit: Sie, error: Any, expected: dict[str, str]) -> None:
    network = {"connect": httpx.ConnectError("fetch failed"), "timeout": httpx.ReadTimeout("The operation was aborted due to timeout")}
    kit.fakes.fetch_company_info_direct.answer = {"companyName": "Bolaget AB"}
    kit.fakes.fetch_provider_sie_files.answer = network.get(error, error) if isinstance(error, str) else error
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieError"]) == (False, expected)
    assert body["companyInfo"]["company_name"] == "Bolaget AB"
    assert self.logged_class(kit.log) == expected["code"]

  @pytest.mark.parametrize(
    ("card", "expected"),
    [({"companyName": "Bolaget AB"}, {"code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "permission"}), (None, {"code": "PROVIDER_AUTH_EXPIRED"})],
  )
  async def test_a_403_is_a_refused_ledger_only_once_the_token_has_answered(self, kit: Sie, card: Any, expected: dict[str, str]) -> None:
    """Reconnecting would mint the same grant and meet the same 403."""
    await kit.connect("briox")
    kit.fakes.fetch_company_info_direct.answer = card
    kit.fakes.fetch_provider_sie_files.answer = ProviderApiError("Briox API error: 403", 403)
    assert (await kit.preview())["sieError"] == expected

  async def test_names_why_when_every_export_failed(self, kit: Sie) -> None:
    failed = {"year": CY, "error": "Fortnox API error: 403", "code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "permission"}
    kit.fakes.fetch_provider_sie_files.answer = fetched(source=[CURRENT_YEAR], failed=[failed])
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieError"]) == (False, {"code": "PROVIDER_RESOURCE_FORBIDDEN", "reason": "permission"})

  async def test_logs_every_failed_year(self, kit: Sie) -> None:
    failed = [{"year": year, "error": "Fortnox API error: 503", "code": "PROVIDER_UPSTREAM_ERROR"} for year in (CY - 1, CY)]
    kit.fakes.fetch_provider_sie_files.answer = fetched(source=[CURRENT_YEAR], failed=failed)
    assert (await kit.preview())["sieError"] == {"code": "PROVIDER_UPSTREAM_ERROR"}
    line = ("SIE export failed (PROVIDER_UPSTREAM_ERROR):", f"{CY - 1}: Fortnox API error: 503; {CY}: Fortnox API error: 503")
    assert line in kit.log.of("info")

  async def test_null_when_the_export_came_back(self, kit: Sie) -> None:
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieError"], self.logged_class(kit.log)) == (True, None, None)

  async def test_null_for_visma_which_serves_no_sie(self, kit: Sie) -> None:
    await kit.connect("visma")
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieError"]) == (False, None)
    assert not kit.fakes.fetch_provider_sie_files.calls

  async def test_null_when_the_source_has_no_year_of_the_default_selection(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched()
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieError"]) == (False, None)

  async def test_names_the_years_already_imported_oldest_first_once_each(self, kit: Sie) -> None:
    await kit.connect("visma")
    for start in (date(2016, 1, 1), date(2014, 7, 1), date(2016, 1, 1), None):
      await insert_sie_import(kit.session, kit.company, kit.user.id, fiscal_year_start=start)
    await insert_sie_import(kit.session, kit.company, kit.user.id, status="failed", fiscal_year_start=date(2012, 1, 1))
    body = await kit.preview()
    assert (body["importedFiscalYears"], body["hasSieData"]) == ([2014, 2016], True)

  async def test_no_imported_years_for_a_company_without_imports(self, kit: Sie) -> None:
    body = await kit.preview()
    assert (body["importedFiscalYears"], body["hasSieData"]) == ([], False)


class TestPreviewCompanyInfo:
  async def test_an_inactive_api_module_fails_the_preview_with_the_way_out(self, kit: Sie) -> None:
    await kit.connect("visma")
    kit.fakes.fetch_company_info_direct.answer = module_refusal()
    response = await kit.get(sie_routes.preview)
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (403, "PROVIDER_API_MODULE_INACTIVE")
    assert "Appar och tillägg" in error["message"]

  async def test_a_transient_failure_leaves_the_card_out(self, kit: Sie) -> None:
    await kit.connect("visma")
    kit.fakes.fetch_company_info_direct.answer = ProviderApiError("Visma API error: 503", 503)
    assert (await kit.preview())["companyInfo"] is None

  async def test_maps_the_card_and_names_the_asset_register(self, kit: Sie) -> None:
    kit.fakes.fetch_company_info_direct.answer = {
      "companyName": "Bolaget AB",
      "organizationNumber": "556677-8899",
      "fiscalYearStart": "07-01",
      "address": {"streetName": "Storgatan", "buildingNumber": "1", "postalZone": "111 22", "cityName": "Stockholm"},
      "contact": {"telephone": "08-1"},
    }
    kit.fakes.fetch_fortnox_asset_preview.answer = {"total": 3, "importable": 2}
    body = await kit.preview()
    assert body["companyInfo"] == {
      "company_name": "Bolaget AB",
      "org_number": "556677-8899",
      "vat_number": None,
      "fiscal_year_start_month": 7,
      "address_line1": "Storgatan 1",
      "postal_code": "111 22",
      "city": "Stockholm",
      "phone": "08-1",
      "email": None,
    }
    assert body["assetStats"] == {"total": 3, "importable": 2}


class TestPreviewYears:
  """#2211: every source year, with the default selection marked."""

  async def test_needs_a_consent_id_before_touching_the_provider(self, kit: Sie) -> None:
    response = await sie_routes.preview(make_request(f"{MIGRATION}/preview"), kit.ctx)
    assert (response.status_code, json_of(response)["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert not kit.fakes.fetch_provider_sie_files.calls

  async def test_carries_every_source_year_on_the_default_selection(self, kit: Sie) -> None:
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieStats"]["fiscalYears"]) == (True, [CY])
    assert body["sourceYears"] == [BROKEN_FIRST_YEAR, CURRENT_YEAR]
    # The preview never sends a selection.
    assert kit.fakes.fetch_provider_sie_files.calls == [(("fortnox", "tok", None), {})]

  async def test_counts_the_read_years_together_and_names_exactly_them(self, kit: Sie) -> None:
    """crm#1037: the wizard shows the counts only while exactly these years are ticked."""
    older = sie(CY - 1, 1, accounts='#KONTO 3001 "Försäljning"\n#KONTO 3010 "Försäljning"')
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY - 1, older), (CY, sie(CY, 1)), source=[BROKEN_FIRST_YEAR, source_year(CY - 1), CURRENT_YEAR])
    assert (await kit.preview())["sieStats"] == {"accountCount": 3, "transactionCount": 2, "fiscalYears": [CY - 1, CY]}

  async def test_leaves_a_failed_year_out_of_the_years_it_names(self, kit: Sie) -> None:
    failed = [{"year": CY - 1, "error": "Provider returned an empty SIE export", "code": "PROVIDER_SIE_FETCH_FAILED"}]
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY, sie(CY)), source=[source_year(CY - 1), CURRENT_YEAR], failed=failed)
    body = await kit.preview()
    assert (body["sieAvailable"], body["sieStats"]["fiscalYears"]) == (True, [CY])

  async def test_hands_the_picker_the_cap_sie_data_enforces(self, kit: Sie) -> None:
    assert (await kit.preview())["maxSelectedYears"] == MAX_SELECTED_FISCAL_YEARS

  async def test_still_lists_the_years_when_none_came_back(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched(source=[BROKEN_FIRST_YEAR], omitted=[BROKEN_FIRST_YEAR])
    body = await kit.preview()
    assert (body["sieAvailable"], body["sourceYears"]) == (False, [BROKEN_FIRST_YEAR])


class TestSieDataYears:
  """#2211, #2238: the ticked years are fetched, the rest are named."""

  async def refused(self, kit: Sie, years: str) -> tuple[int, dict[str, Any]]:
    response = await kit.get(sie_routes.sie_data, years=years)
    return response.status_code, json_of(response)["error"]

  async def test_needs_a_consent_id(self, kit: Sie) -> None:
    assert (await sie_routes.sie_data(make_request(f"{MIGRATION}/sie-data"), kit.ctx)).status_code == 400

  @pytest.mark.parametrize("years", [f"{CY},abc", "", ",", "2024.5", "24"])
  async def test_refuses_a_malformed_selection_before_the_provider(self, kit: Sie, years: str) -> None:
    status, error = await self.refused(kit, years)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert not kit.fakes.fetch_provider_sie_files.calls

  async def test_falls_back_to_the_default_selection(self, kit: Sie) -> None:
    body = await kit.sie_data()
    assert kit.fakes.fetch_provider_sie_files.calls[0][1] == {"years": None}
    assert [f["fiscalYear"] for f in body["fileStatuses"]] == [CY]
    assert (body["failedYears"], body["omittedYears"]) == ([], [BROKEN_FIRST_YEAR])
    assert (body["newFileCount"], body["replacedFileCount"]) == (1, 0)

  async def test_passes_the_ticked_years_deduplicated_and_oldest_first(self, kit: Sie) -> None:
    broken = sie(CY - 4, start=f"{CY - 4}0901", end=f"{CY - 3}1231")
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY - 4, broken), (CY, sie(CY)))
    body = await kit.sie_data(f"{CY},{CY - 4},{CY}")
    assert kit.fakes.fetch_provider_sie_files.calls[0][1] == {"years": [CY - 4, CY]}
    assert [f["fiscalYear"] for f in body["fileStatuses"]] == [CY - 4, CY]

  async def test_accepts_the_cap_and_refuses_one_more_before_any_provider_call(self, kit: Sie) -> None:
    at_cap = [CY - i for i in range(MAX_SELECTED_FISCAL_YEARS)]
    await kit.sie_data(",".join(map(str, at_cap)))
    assert kit.fakes.fetch_provider_sie_files.calls[0][1] == {"years": sorted(at_cap)}
    kit.fakes.fetch_provider_sie_files.calls.clear()
    kit.fakes.resolve_consent.calls.clear()
    status, error = await self.refused(kit, ",".join(map(str, [*at_cap, CY - MAX_SELECTED_FISCAL_YEARS])))
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert str(MAX_SELECTED_FISCAL_YEARS) in error["message"]
    assert not kit.fakes.fetch_provider_sie_files.calls
    assert not kit.fakes.resolve_consent.calls

  async def test_refuses_a_year_the_source_does_not_have(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = FiscalYearSelectionError([CY - 7])
    status, error = await self.refused(kit, f"{CY},{CY - 7}")
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert str(CY - 7) in error["message"]

  @pytest.mark.parametrize(("years", "named"), [(str(CY - 7), str(CY - 7)), (None, f"{CY - 2}-{CY}")])
  async def test_names_the_selection_when_no_year_came_back(self, kit: Sie, years: str | None, named: str) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched(source=[CURRENT_YEAR], omitted=[CURRENT_YEAR])
    response = await kit.get(sie_routes.sie_data, **({"years": years} if years else {}))
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (404, "PROVIDER_SIE_NO_YEARS")
    assert named in error["message"]

  async def test_refuses_a_provider_without_sie(self, kit: Sie) -> None:
    await kit.connect("visma")
    response = await kit.get(sie_routes.sie_data)
    assert json_of(response)["error"]["code"] == "PROVIDER_SIE_NOT_SUPPORTED"

  async def test_an_unbalanced_newest_year_answers_the_validation(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY, sie(CY, 1).replace("-1250.00", "-1000.00")))
    response = await kit.get(sie_routes.sie_data)
    body = json_of(response)
    assert (response.status_code, body["error"], body["validation"]["valid"]) == (400, "validation", False)

  async def test_marks_the_year_a_completed_import_holds_on_its_own_file(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY - 1, sie(CY - 1)), (CY, sie(CY)))
    bounds = {"fiscal_year_start": date(CY - 1, 1, 1), "fiscal_year_end": date(CY - 1, 12, 31)}
    import_id = await insert_sie_import(kit.session, kit.company, kit.user.id, imported_at=datetime(CY, 1, 15, 10, tzinfo=UTC), **bounds)
    body = await kit.sie_data(f"{CY - 1},{CY}")
    older, newer = body["fileStatuses"]
    assert older["previousImport"]["id"] == import_id
    assert older["previousImport"]["fiscalYearStart"] == f"{CY - 1}-01-01"
    assert (older["alreadyImported"], older["importedAt"]) == (True, older["previousImport"]["importedAt"])
    assert (newer["previousImport"], newer["alreadyImported"], newer["importedAt"]) == (None, False, None)
    assert older["storagePath"] != newer["storagePath"]
    assert (body["newFileCount"], body["replacedFileCount"]) == (1, 1)


class TestServerSideArchive:
  """The fetched text stays on the server: /sie-data answers a path, /import-sie reads it back by that path."""

  FY2025, FY2026 = sie(2025, 3), sie(2026, 5)
  OPTIONS = {"createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True}
  MAPPINGS = [
    {"sourceAccount": "1930", "sourceName": "Företagskonto", "targetAccount": "1930"},
    {"sourceAccount": "3001", "sourceName": "Försäljning tjänster", "targetAccount": "3001"},
  ]

  @pytest.fixture(autouse=True)
  def _two_years(self, kit: Sie, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((2025, self.FY2025), (2026, self.FY2026))
    monkeypatch.setattr(intake.asyncio, "sleep", Fakes(monkeypatch).patch(intake.asyncio, "sleep"))

  async def test_archives_every_year_and_answers_paths_sizes_and_counts(self, kit: Sie) -> None:
    response = await kit.get(sie_routes.sie_data, years="2025,2026")
    body = json_of(response)
    for status, content in zip(body["fileStatuses"], (self.FY2025, self.FY2026), strict=True):
      assert re.fullmatch(rf"{kit.company}/sie-intake/[a-f0-9-]{{36}}\.se", status["storagePath"])
      assert status["filename"] == f"migration-sie-{status['fiscalYear']}.se"
      assert status["bytes"] == len(content.encode())
      assert await file_storage().get(f"sie-files/{status['storagePath']}") == content.encode()
    assert [f["voucherCount"] for f in body["fileStatuses"]] == [3, 5]
    assert body["theater"]["totalVouchers"] == 8
    assert [a["number"] for a in body["accounts"]] == ["1930", "3001"]
    assert not {"rawContent", "parsed"} & set(body)
    assert "#VER" not in text_of(response)
    assert "#TRANS" not in text_of(response)

  async def test_a_refetched_export_reuses_its_path(self, kit: Sie, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await kit.sie_data("2025,2026")
    put = Fakes(monkeypatch).patch(type(file_storage()), "put", AssertionError("the bucket is write once"))
    second = await kit.sie_data("2025,2026")
    assert [f["storagePath"] for f in first["fileStatuses"]] == [f["storagePath"] for f in second["fileStatuses"]]
    assert not put.calls

  async def test_uploads_again_after_a_storage_timeout(self, kit: Sie, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = type(file_storage())
    real, attempts = storage.put, []

    async def flaky(self: Any, key: str, content: bytes, content_type: str) -> None:
      attempts.append(key)
      if len(attempts) == 1:
        raise TimeoutError("timeout")
      await real(self, key, content, content_type)

    monkeypatch.setattr(storage, "put", flaky)
    body = await kit.sie_data("2025,2026")
    assert len(body["fileStatuses"]) == 2
    assert len(attempts) == 3
    assert attempts[0] == attempts[1]

  async def test_storage_that_keeps_failing_is_not_a_provider_failure(self, kit: Sie, monkeypatch: pytest.MonkeyPatch) -> None:
    """PH 193."""

    async def down(*_args: Any) -> None:
      raise TimeoutError("timeout")

    monkeypatch.setattr(type(file_storage()), "put", down)
    response = await kit.get(sie_routes.sie_data, years="2025,2026")
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (503, "SIE_INTAKE_ARCHIVE_UNAVAILABLE")
    assert "Bokföringen hämtades" in error["message"]
    assert "Inget har importerats" in error["message"]
    assert "leverantören" not in error["message"]

  async def test_never_overwrites_a_different_object_at_the_path(self, kit: Sie) -> None:
    path = (await kit.sie_data("2025,2026"))["fileStatuses"][0]["storagePath"]
    await kit.stored("something else", path)
    response = await kit.get(sie_routes.sie_data, years="2025,2026")
    assert (response.status_code, json_of(response)["error"]["code"]) == (502, "PROVIDER_SIE_FETCH_FAILED")
    assert await file_storage().get(f"sie-files/{path}") == b"something else"

  async def test_400_for_the_old_shape_that_posted_the_content(self, kit: Sie) -> None:
    response = await kit.import_sie(rawContent=self.FY2026, mappings=self.MAPPINGS, options=self.OPTIONS)
    assert (response.status_code, json_of(response)["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert not kit.fakes.submit_sie_job.calls

  @pytest.mark.parametrize(
    "path",
    [
      "11111111-1111-4111-8111-111111111111/sie-intake/0f8fad5b-d9cb-469f-a165-70867728950e.se",
      "{own}/sie-intake/../../11111111-1111-4111-8111-111111111111/sie-intake/0f8fad5b-d9cb-469f-a165-70867728950e.se",
      "{own}/sie-jobs/0f8fad5b-d9cb-469f-a165-70867728950e.se",
      "{own}/sie-intake/export.se",
    ],
  )
  async def test_403_without_asking_storage_for_what_is_not_its_own(self, kit: Sie, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    asked = Fakes(monkeypatch).patch(type(file_storage()), "get", self.FY2026.encode())
    response = await kit.import_sie(storagePath=path.replace("{own}", str(kit.company)), mappings=self.MAPPINGS, options=self.OPTIONS)
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (403, "FORBIDDEN")
    assert "hör inte till det här företaget" in error["message"]
    assert not asked.calls
    assert not kit.fakes.submit_sie_job.calls

  async def test_404_for_an_own_path_without_a_file(self, kit: Sie) -> None:
    response = await kit.import_sie(storagePath=kit.path(), mappings=self.MAPPINGS, options=self.OPTIONS)
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (404, "NOT_FOUND")
    assert "Hämta bokföringsdatan" in error["message"]
    assert not kit.fakes.submit_sie_job.calls

  async def test_a_large_year_passes_with_small_bodies_both_ways(self, kit: Sie) -> None:
    kit.fakes.patch(sie_routes, "build_mapping_targets", [])
    large = sie(2026, 1_000, description="x" * 5_000)
    assert len(large.encode()) > 4.5 * 1024 * 1024
    kit.fakes.fetch_provider_sie_files.answer = fetched((2026, large))
    response = await kit.get(sie_routes.sie_data, years="2026")
    assert len(response.body) < 64 * 1024
    (file,) = json_of(response)["fileStatuses"]
    imported = await kit.import_sie(storagePath=file["storagePath"], filename=file["filename"], mappings=self.MAPPINGS, options=self.OPTIONS)
    assert imported.status_code == 202
    assert kit.fakes.submit_sie_job.args[0][2] == large


class TestSourceVatCodes:
  """#2585: the momskod each account has in the source system."""

  ACCOUNTS = '#KONTO 2611 "Utgående moms 25%"\n#KONTO 3041 "Försäljn tjänst sv"\n#KONTO 4056 "Inköp varor EU"\n#KONTO 3001 "Uttag"'

  @pytest.fixture(autouse=True)
  def _chart(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((CY, sie(CY, accounts=self.ACCOUNTS)))

  async def mappings(self, kit: Sie) -> dict[str, dict[str, Any]]:
    return {m["sourceAccount"]: m for m in (await kit.sie_data())["mappings"]}

  async def test_prefills_from_the_fortnox_chart_and_keeps_the_verbatim_code(self, kit: Sie) -> None:
    codes = {"1930": None, "2611": "U1", "3041": "MP1", "4056": "IVEU", "3001": "UT"}
    kit.fakes.fetch_accounting_accounts_direct.answer = [
      {"accountNumber": number, "name": number, "active": True, **({"vatCode": code} if code else {})} for number, code in codes.items()
    ]
    mappings = await self.mappings(kit)
    assert kit.fakes.fetch_accounting_accounts_direct.args == [("fortnox", "tok")]
    for number, code, treatment in (("3041", "MP1", "standard_25"), ("4056", "IVEU", "reverse_charge_eu_goods")):
      row = mappings[number]
      assert (row["providerVatCode"], row["providerVatTreatment"], row["defaultVatTreatment"]) == (code, treatment, treatment)
      # A suggestion, not a reviewed value.
      assert (row["vatTreatmentReviewed"], row["requiresVatTreatmentReview"]) == (False, True)
    # No treatment exists for uttag (ruta 06): the code is shown, the row is left to the label suggestion.
    assert (mappings["3001"]["providerVatCode"], mappings["3001"]["providerVatTreatment"]) == ("UT", None)
    assert mappings["3001"].get("defaultVatTreatment") is None
    for number in ("2611", "1930"):
      assert "providerVatCode" not in mappings[number]

  @pytest.mark.parametrize("answer", [RuntimeError("Fortnox API error: 503"), []])
  async def test_answers_without_codes_when_there_are_none(self, kit: Sie, answer: Any) -> None:
    kit.fakes.fetch_accounting_accounts_direct.answer = answer
    mappings = await self.mappings(kit)
    assert len(mappings) == 5
    assert not any({"providerVatCode", "providerVatTreatment"} & set(row) for row in mappings.values())
    assert mappings["3041"].get("defaultVatTreatment") is None
    assert bool(kit.log.of("warn")) is isinstance(answer, Exception)


ONE_SALE = "\n".join(
  [
    "#FLAGGA 0",
    "#SIETYP 4",
    '#FNAMN "Migrerad AB"',
    "#RAR 0 20260101 20261231",
    '#KONTO 1930 "Företagskonto"',
    '#KONTO 3001 "Försäljning"',
    '#VER A 1 20260115 "Sale"',
    "{",
    "#TRANS 1930 {} 100.00",
    "#TRANS 3001 {} -100.00",
    "}",
  ]
)
MAPPINGS = [
  {"sourceAccount": "1930", "sourceName": "Företagskonto", "targetAccount": "1930"},
  {"sourceAccount": "3001", "sourceName": "Försäljning", "targetAccount": "3001"},
]

CHANGED_RETRY_SENTENCE = (
  "Den här filen har redan en import för räkenskapsåret, med en annan kontomappning eller andra inställningar än de du valde nu. "
  + "Ska filen läsas in med de nya valen: öppna importhistoriken och ångra den tidigare importen först."
)


class TestImportSie:
  @pytest_asyncio.fixture(autouse=True)
  async def _file(self, kit: Sie) -> None:
    self.kit = kit
    self.path = await kit.stored(ONE_SALE)

  async def post(self, error: Exception | None = None, **options: Any) -> tuple[int, dict[str, Any]]:
    if error is not None:
      self.kit.fakes.submit_sie_job.answer = error
    options = {"createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True, **options}
    response = await self.kit.import_sie(storagePath=self.path, filename="migration-sie-2026.se", mappings=MAPPINGS, options=options)
    body = json_of(response)
    return response.status_code, body.get("error", body)

  async def test_400_without_the_path_or_the_mappings(self) -> None:
    bodies: tuple[dict[str, Any], ...] = ({"options": {}}, {"mappings": MAPPINGS, "options": {}}, {"storagePath": self.path, "options": {}})
    for body in bodies:
      assert (await self.kit.import_sie(**body)).status_code == 400
    assert not self.kit.fakes.submit_sie_job.calls

  @pytest.mark.parametrize("options", [None, False, 0, ""])
  async def test_400_for_falsy_options(self, options: Any) -> None:
    response = await self.kit.import_sie(storagePath=self.path, mappings=MAPPINGS, options=options)
    assert (response.status_code, json_of(response)["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert not self.kit.fakes.submit_sie_job.calls

  @pytest.mark.parametrize("options", [{}, [], True])
  async def test_options_that_name_nothing_take_the_defaults(self, options: Any) -> None:
    """The guard is `!options`: an empty object is truthy in JavaScript."""
    response = await self.kit.import_sie(storagePath=self.path, mappings=MAPPINGS, options=options)
    assert response.status_code == 202
    (args,) = self.kit.fakes.submit_sie_job.args
    assert args[4] == {"filename": "migration-sie-2026-01-01.se", "updateAccountNames": True, "onExistingPeriod": "block"}

  @pytest.mark.parametrize(
    ("message", "pg_code", "status", "code", "sentence"),
    [
      ("Existing SIE import requires reviewed replacement or reconciliation", "55000", 409, "SIE_IMPORT_PERIOD_ALREADY_IMPORTED", "importhistoriken"),
      (
        "SIE retry has different mapping or options",
        "23505",
        409,
        "SIE_IMPORT_PERIOD_ALREADY_IMPORTED",
        CHANGED_RETRY_SENTENCE,
      ),
      ("Legacy SIE import requires reviewed reconciliation before replacement", "55000", 409, "SIE_IMPORT_LEGACY_REVIEW_REQUIRED", ""),
      ("Fiscal period is locked or closed", "55000", 409, "CONFLICT", ""),
      (
        "SIE import is unfinished: resume or undo it",
        "55000",
        409,
        "SIE_IMPORT_UNFINISHED",
        "En annan SIE-import för företaget är inte klar än.",
      ),
      ('could not obtain lock on row in relation "fiscal_periods"', "55P03", 503, "TRANSIENT_ERROR", "försök igen"),
      ("TypeError: fetch failed", "", 500, "SIE_IMPORT_UNEXPECTED", ""),
    ],
  )
  async def test_a_refused_job_answers_the_uploads_code(self, message: str, pg_code: str, status: int, code: str, sentence: str) -> None:
    answered, error = await self.post(job_database_error(message, pg_code))
    assert (answered, error["code"]) == (status, code)
    assert sentence in error["message"]
    if status == 409:
      assert error["requestId"] == "req_test"
      assert "kunde inte bekräftas" not in error["message"]

  async def test_any_other_unique_violation_stays_a_conflict(self) -> None:
    assert job_database_error('duplicate key value violates unique constraint "x"', "23505").code == "CONFLICT"

  async def test_a_sentence_for_the_reader_is_the_answer(self) -> None:
    """2026-11-12: a fiscal year that overlaps a company year without matching it."""
    sentence = "SIE-filens räkenskapsår (2026-09-21 till 2027-12-31) överlappar men matchar inte ett befintligt räkenskapsår i Fortknox."
    status, error = await self.post(user_facing(RuntimeError(sentence)))
    assert (status, error["message"]) == (400, sentence)
    assert error["code"] != "SIE_IMPORT_UNEXPECTED"
    assert not self.kit.log.of("error")

  async def test_an_unexpected_failure_stays_unexpected(self) -> None:
    status, error = await self.post(RuntimeError("socket hang up"))
    assert (status, error["code"]) == (500, "SIE_IMPORT_UNEXPECTED")
    assert len(self.kit.log.of("error")) == 1

  async def test_names_the_verifikat_corrected_since_the_import_it_replaces(self) -> None:
    """PH 223."""
    sentence = live_correction_sentence([LiveCorrection(original="D980", correction="D1471")], "replace")
    code = "SIE_IMPORT_HAS_LIVE_CORRECTION"
    status, error = await self.post(user_facing(SIEJobDatabaseError(sentence, code, "55000"), code), supersedesImportId="import-0")
    assert (status, error["code"], error["message"], error["requestId"]) == (409, code, sentence, "req_test")

  async def test_202_with_the_import_id_when_the_job_is_accepted(self) -> None:
    status, body = await self.post()
    assert (status, body) == (202, {"importId": "job-1", "state": "queued", "warnings": [], "statusUrl": "/api/import/sie/job-1"})
    company_id, user_id, content, mappings, options, original, source, arrival = self.kit.fakes.submit_sie_job.args[0]
    assert (company_id, user_id, content, mappings) == (self.kit.company, self.kit.user.id, ONE_SALE, MAPPINGS)
    assert (options["filename"], options["onExistingPeriod"], options["updateAccountNames"]) == ("migration-sie-2026-01-01.se", "block", True)
    assert (original.name, original.content) == ("migration-sie-2026.se", ONE_SALE.encode())
    # The verifikat's commit label says how the books came in.
    assert (source, arrival["source"], arrival["via"]) == ("provider_migration", "migration", "provider_migration")

  @pytest.mark.parametrize(
    ("sent", "expected"),
    [
      ({"supersedesImportId": "import-0"}, ("replace", True)),
      ({"updateAccountNames": False}, ("block", False)),
      ({"updateAccountNames": None}, ("block", True)),
    ],
  )
  async def test_replaces_only_when_an_import_is_named_and_keeps_the_name_choice(self, sent: dict[str, Any], expected: tuple[str, bool]) -> None:
    await self.post(**sent)
    options = self.kit.fakes.submit_sie_job.args[0][4]
    assert (options["onExistingPeriod"], options["updateAccountNames"]) == expected

  async def test_a_validation_error_answers_the_validators_sentence(self) -> None:
    sentence = "SIE-verifikation LESSLIE3 (2025-01-02) ligger utanför räkenskapsåret."
    status, error = await self.post(SIEJobValidationError(sentence))
    assert (status, error["code"], error["message"], error["requestId"]) == (400, "VALIDATION_ERROR", sentence, "req_test")

  async def test_a_code_with_its_own_entry_keeps_the_registry_text(self) -> None:
    refusal = SIEJobValidationError(
      "Målkonton 9999 stöds inte i balans- och resultatrapporterna.", "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9999"]}
    )
    status, error = await self.post(refusal)
    assert (status, error["code"], error["details"]) == (400, "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9999"]})
    assert "1000-8999" in error["message"]
    assert "1000-8999" in error["message_en"]

  async def test_names_the_unmapped_accounts(self) -> None:
    mappings = [MAPPINGS[0], {**MAPPINGS[1], "targetAccount": ""}]
    response = await self.kit.import_sie(storagePath=self.path, mappings=mappings, options={"createFiscalPeriod": True})
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (400, "SIE_IMPORT_UNMAPPED_ACCOUNTS")
    assert error["details"]["unmappedAccounts"] == [{"account": "3001", "name": "Försäljning"}]
    assert not self.kit.fakes.submit_sie_job.calls

  async def test_warns_about_mojibake_without_blocking(self) -> None:
    mojibake = ONE_SALE.replace("Företagskonto", "F\u201dretagskonto").replace("Försäljning", "F\u201drs\u201eljning").replace("Sale", "L\u201dneutbetalning")
    await self.kit.stored(mojibake, self.path)
    status, body = await self.post()
    assert status == 202
    assert len(self.kit.fakes.submit_sie_job.calls) == 1
    (warning,) = body["warnings"]
    assert "felaktigt teckenkodad" in warning
    # The first flagged string is the example.
    assert "F\u201dretagskonto" in warning
    # The workspace files warnings with these phrases into other cards.
    assert "hoppades över" not in warning
    assert "förts om till eget kapital" not in warning
    ((message, facts),) = self.kit.log.of("warn")
    assert (message, facts["artifactCount"]) == ("import-sie: CP1252 mojibake artifacts in SIE text", 3)

  async def test_adds_no_warning_for_clean_content(self) -> None:
    _, body = await self.post()
    assert body["warnings"] == []
    assert not self.kit.log.of("warn")

  async def test_leaves_saving_the_mappings_to_the_job(self) -> None:
    """import-sie-no-direct-savemappings.test.ts: a direct save here once failed every provider import."""
    source = Path(sie_routes.__file__).read_text()
    assert "save_mappings" not in source
    assert "sie_service.submit_sie_job(" in source


CLASS_9 = ("9000", "9010", "9999")
CLASS_9_CHART = [
  '#KONTO 1930 "Företagskonto"',
  '#KONTO 2099 "Årets resultat"',
  '#KONTO 3001 "Försäljning tjänster"',
  '#KONTO 9000 "Debiterbar tid"',
  '#KONTO 9010 "Motkonto tid"',
  '#KONTO 9999 "OBS-konto"',
]
CLASS_9_2025 = [
  "#FLAGGA 0",
  '#PROGRAM "Fortnox" 3.0',
  "#SIETYP 4",
  '#FNAMN "Konsultbolaget AB"',
  "#RAR 0 20250101 20251231",
  *CLASS_9_CHART,
  '#VER A 1 20250115 "Faktura 1"',
  "{",
  "#TRANS 1930 {} 1000.00",
  "#TRANS 3001 {} -1000.00",
  "}",
]
CLASS_9_2026 = [
  "#FLAGGA 0",
  '#PROGRAM "Fortnox" 3.0',
  "#SIETYP 4",
  '#FNAMN "Konsultbolaget AB"',
  "#RAR 0 20260101 20261231",
  "#RAR -1 20250101 20251231",
  *CLASS_9_CHART,
  "#IB 0 1930 1000.00",
  "#IB 0 2099 -1000.00",
  '#VER A 1 20260110 "Tidrapport vecka 2"',
  "{",
  "#TRANS 9000 {} 4000.00",
  "#TRANS 9010 {} -4000.00",
  "}",
  '#VER A 2 20260215 "Okänd inbetalning"',
  "{",
  "#TRANS 1930 {} 500.00",
  "#TRANS 9999 {} -500.00",
  "}",
  "#RES 0 9000 4000.00",
  "#RES 0 9010 -4000.00",
]
FORTNOX_YEAR = [
  "#FLAGGA 0",
  '#PROGRAM "Fortnox" 3.57.11',
  "#SIETYP 4",
  '#FNAMN "Exempelgården AB"',
  "#RAR 0 20260101 20261231",
  '#KONTO 0099 "Systemkonto"',
  '#KONTO 0999 "Inköp gården"',
  '#KONTO 1930 "Företagskonto"',
  '#KONTO 2641 "Debiterad ingående moms"',
  '#VER X 1 20260120 "Kundbet Testkund (259)"',
  "{",
  "#TRANS 0099 {} 2295.00",
  "#TRANS 0099 {} -2295.00",
  "}",
  '#VER E 12 20260126 "Levbet Exempelfoder AB (215)"',
  "{",
  "#TRANS 1930 {} -2117.00",
  "#TRANS 2641 {} 423.40",
  "#TRANS 0999 {} 1693.60",
  "}",
  '#VER E 13 20260215 "Levbet Veterinären i byn (298)"',
  "{",
  "#TRANS 1930 {} -575.00",
  "#TRANS 2641 {} 115.00",
  "#TRANS 0999 {} 460.00",
  "}",
]


@pytest.mark.needs_stub("api.sie.service.suggest_sie_mappings")
class TestRealJobAdmission:
  """sie-data-class9.test.ts (#3312) and sie-data-source-system-accounts.test.ts: the parser, the mapper and the job's
  own validator, which later import_export chunks port, so every service here is the real one."""

  @pytest.fixture(autouse=True)
  def _real(self, kit: Sie, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "submit_sie_job", REAL_SUBMIT)

  async def submit(self, kit: Sie, file: dict[str, Any], mappings: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
    options = {"createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True}
    response = await kit.import_sie(storagePath=file["storagePath"], filename=file["filename"], mappings=mappings, options=options)
    body = json_of(response)
    return response.status_code, body.get("error", body)

  async def test_class_9_amounts_go_to_2999_and_the_year_is_accepted(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((2025, "\n".join(CLASS_9_2025)), (2026, "\n".join(CLASS_9_2026)))
    data = await kit.sie_data("2025,2026")
    for number in CLASS_9:
      mapping = next(m for m in data["mappings"] if m["sourceAccount"] == number)
      assert (mapping["targetAccount"], mapping["targetName"]) == ("2999", "OBS-konto")
    status, body = await self.submit(kit, data["fileStatuses"][1], data["mappings"])
    assert (status, body["state"]) == (202, "queued")

  async def test_a_class_9_target_someone_chose_is_refused_by_name(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((2026, "\n".join(CLASS_9_2026)))
    data = await kit.sie_data("2026")
    chosen = [{**m, "targetAccount": "9998"} if m["sourceAccount"] == "9999" else m for m in data["mappings"]]
    status, error = await self.submit(kit, data["fileStatuses"][0], chosen)
    assert (status, error["code"], error["details"]) == (400, "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9998"]})

  async def test_names_the_definitions_no_selected_year_uses(self, kit: Sie) -> None:
    """#63."""
    older = "\n".join(CLASS_9_2025).replace("#KONTO 1930", '#KONTO 2440 "Leverantörsskulder"\n#KONTO 1930')
    kit.fakes.fetch_provider_sie_files.answer = fetched((2025, older), (2026, "\n".join(CLASS_9_2026)))
    data = await kit.sie_data("2025,2026")
    assert [account["number"] for account in data["preview"]["unusedAccounts"]] == ["2440"]
    # The default still maps it: the switch is the user's.
    assert any(m["sourceAccount"] == "2440" for m in data["mappings"])

  async def test_lists_the_companys_own_0999_and_leaves_fortnox_0099_out(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((2026, "\n".join(FORTNOX_YEAR)))
    data = await kit.sie_data("2026")
    offered = {m["sourceAccount"]: m for m in data["mappings"]}
    assert (offered["0999"]["sourceName"], offered["0999"]["targetAccount"]) == ("Inköp gården", "")
    assert "0099" not in offered
    assert data["preview"]["mappingStatus"]["unmapped"] == 1

  async def test_refuses_the_year_while_0999_has_no_target_and_takes_it_with_one(self, kit: Sie) -> None:
    kit.fakes.fetch_provider_sie_files.answer = fetched((2026, "\n".join(FORTNOX_YEAR)))
    data = await kit.sie_data("2026")
    hidden = [m for m in data["mappings"] if m["sourceAccount"] != "0999"]
    status, error = await self.submit(kit, data["fileStatuses"][0], hidden)
    assert (status, error["code"]) == (400, "SIE_IMPORT_UNMAPPED_ACCOUNTS")
    assert "0999 Inköp gården (2 verifikationer, till exempel E12)" in error["message"]
    chosen = [{**m, "targetAccount": "4010"} if m["sourceAccount"] == "0999" else m for m in data["mappings"]]
    assert (await self.submit(kit, data["fileStatuses"][0], chosen))[0] == 202
