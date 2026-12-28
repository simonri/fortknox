"""Port of src/extensions/general/arcim-migration/__tests__/migration-step-errors.test.ts: what /migrate does with a step that
fails. A connection-level failure (expired grant, missing licence, inactive API module) dooms the remaining calls and is
raised; any other is recorded on stepErrors and the run goes on. A 403 on one register, once the token has answered, is not a
connection-level failure.

The company's settings, its members and the transaction are real; the provider's answers are replaced."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.migration_providers import migration_run, provider_client
from api.migration_providers.import_assets import FortnoxAssetScopesRequiredError
from api.migration_providers.migration_run import MigrationOptions, execute_migration
from api.migration_providers.provider_errors import FortnoxApiError
from api.models.user import User
from api.tests.import_export.arcim import Fakes, ProviderApiError, visma_module_refusal
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STEPS = {"import_company_info": False, "import_assets": False, "reconcile_vouchers": False, "suggest_parties": False, "grant_proven": False}
COMPANY_CARD = {"companyName": "Bolaget AB", "address": {}}


def visma_error(status: int) -> ProviderApiError:
  return ProviderApiError(f"Visma API error: {status}", status)


class Orchestrator:
  def __init__(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
    self.session, self.company, self.user_id = session, company, user.id
    self.company_info = fakes.patch(provider_client, "fetch_company_info_direct")
    self.assets = fakes.patch(migration_run, "import_provider_assets")
    self.parties = fakes.patch(migration_run, "suggest_parties_for_company", {"created": 0, "attached": 0, "skipped": 0})
    fakes.patch(provider_client, "resolve_consent", {"consent": {"provider": "visma"}, "accessToken": "tok", "providerCompanyId": None})
    self.progress: list[dict[str, Any]] = []

  async def run(self, **steps: bool) -> dict[str, Any]:
    options = MigrationOptions(consent_id=str(uuid4()), company_id=str(self.company), user_id=str(self.user_id), **{**STEPS, **steps})
    return await execute_migration(self.session, options, on_progress=self.progress.append)

  async def settings(self, **values: Any) -> dict[str, Any]:
    owned = {"c": self.company, "u": self.user_id}
    await self.session.execute(text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u) ON CONFLICT (company_id) DO NOTHING"), owned)
    if values:
      sets = ", ".join(f"{column} = :{column}" for column in values)
      await self.session.execute(text(f"UPDATE company_settings SET {sets} WHERE company_id = :c"), {**values, "c": self.company})
    found = await self.session.execute(text("SELECT * FROM company_settings WHERE company_id = :c"), {"c": self.company})
    return dict(found.mappings().one())


@pytest.fixture
def orchestrator(worker_session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Orchestrator:
  return Orchestrator(worker_session, company, user, Fakes(monkeypatch))


class TestStepErrorSurfacing:
  async def test_raises_when_a_step_fails_with_an_inactive_api_module_the_run_is_doomed(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = visma_module_refusal()
    with pytest.raises(ProviderApiError, match="403"):
      await orchestrator.run(import_assets=True)
    assert orchestrator.progress[-1] == {"status": "failed", "error": "Visma API error: 403 Forbidden", "progress": 0}

  async def test_raises_a_doomed_company_info_step_too_instead_of_settling_for_imported_false(self, orchestrator: Orchestrator) -> None:
    orchestrator.company_info.answer = visma_module_refusal()
    with pytest.raises(ProviderApiError, match="403"):
      await orchestrator.run(import_company_info=True)

  async def test_records_a_non_fatal_classified_failure_on_step_errors_with_the_registry_swedish_message(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = visma_error(500)
    message = "Leverantören svarade med ett fel. Försök igen om en stund."
    # The step failed before it had a result: no assets section.
    assert await orchestrator.run(import_assets=True) == {"stepErrors": [{"step": "assets", "code": "PROVIDER_UPSTREAM_ERROR", "message": message}]}

  async def test_records_an_unclassified_failure_with_a_generic_swedish_sentence_carrying_the_raw_reason(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = RuntimeError("boom")
    results = await orchestrator.run(import_assets=True)
    assert results["stepErrors"] == [{"step": "assets", "code": None, "message": "Leverantören svarade med ett fel: boom"}]

  async def test_names_a_register_fortnox_refuses_with_http_400_for_the_connecting_user_not_a_bare_400(self, orchestrator: Orchestrator) -> None:
    """crm#1014: the live answer for a Fortnox user who may not read a register."""
    body = '{"ErrorInformation":{"error":1,"message":"Saknar behörighet för leverantörsfaktura.","code":2002182}}'
    orchestrator.assets.answer = FortnoxApiError("Fortnox API error: 400", 400, body)
    [error] = (await orchestrator.run(import_assets=True))["stepErrors"]
    assert (error["step"], error["code"]) == ("assets", "PROVIDER_RESOURCE_FORBIDDEN")
    assert "användaren som kopplade Fortnox" in error["message"]
    assert "Saknar behörighet för leverantörsfaktura." in error["message"]

  async def test_does_not_treat_a_step_that_never_called_the_provider_as_proof_of_the_grant(self, orchestrator: Orchestrator) -> None:
    orchestrator.company_info.answer = None
    orchestrator.assets.answer = visma_error(403)
    with pytest.raises(ProviderApiError, match="403"):
      await orchestrator.run(import_company_info=True, import_assets=True)

  async def test_lets_data_fetched_earlier_in_the_run_prove_the_grant_for_an_opaque_403_later(self, orchestrator: Orchestrator) -> None:
    await orchestrator.settings(company_name="Bolaget AB")
    orchestrator.company_info.answer = COMPANY_CARD
    orchestrator.assets.answer = visma_error(403)
    [error] = (await orchestrator.run(import_company_info=True, import_assets=True))["stepErrors"]
    assert (error["step"], error["code"]) == ("assets", "PROVIDER_RESOURCE_FORBIDDEN")
    assert "Återanslut för att fortsätta" not in error["message"]

  async def test_reads_an_opaque_403_as_one_closed_register_when_an_earlier_request_proved_the_grant(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = visma_error(403)
    [error] = (await orchestrator.run(import_assets=True, grant_proven=True))["stepErrors"]
    assert error["code"] == "PROVIDER_RESOURCE_FORBIDDEN"

  async def test_still_raises_a_403_on_the_first_provider_call_of_the_run_that_one_can_be_a_dead_grant(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = visma_error(403)
    with pytest.raises(ProviderApiError, match="403"):
      await orchestrator.run(import_assets=True)

  async def test_does_not_let_an_opaque_403_on_the_company_info_probe_abort_the_run(self, orchestrator: Orchestrator) -> None:
    orchestrator.company_info.answer = visma_error(403)
    results = await orchestrator.run(import_company_info=True, import_assets=True)
    assert results["companyInfo"] == {"imported": False}
    [error] = results["stepErrors"]
    assert (error["step"], error["code"]) == ("companyInfo", "PROVIDER_RESOURCE_FORBIDDEN")
    assert len(orchestrator.assets.calls) == 1

  async def test_reports_a_consent_without_the_fortnox_assets_scope_instead_of_failing_the_run(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = FortnoxAssetScopesRequiredError()
    assert await orchestrator.run(import_assets=True) == {"assets": {"total": 0, "imported": 0, "skipped": 0, "scopesMissing": True}}

  async def test_returns_no_step_errors_when_every_enabled_step_succeeds(self, orchestrator: Orchestrator) -> None:
    orchestrator.assets.answer = {"total": 2, "imported": 2, "skipped": 0}
    results = await orchestrator.run(import_assets=True)
    assert results == {"assets": {"total": 2, "imported": 2, "skipped": 0}}
    assert orchestrator.progress == [
      {"status": "importing", "currentStep": "Importerar anläggningstillgångar...", "progress": 92},
      {"status": "completed", "results": results, "progress": 100},
    ]

  async def test_keeps_what_earlier_steps_wrote_and_goes_on_when_the_database_refuses_a_step(
    self, orchestrator: Orchestrator, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Accounted's steps each wrote in transactions of their own; here they share the request's session."""
    await orchestrator.settings(company_name=None)
    orchestrator.company_info.answer = COMPANY_CARD

    async def refused(session: AsyncSession, **_options: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(migration_run, "import_provider_assets", refused)
    results = await orchestrator.run(import_company_info=True, import_assets=True, reconcile_vouchers=True)
    assert [error["step"] for error in results["stepErrors"]] == ["assets"]
    assert results["reconciliation"] == {"scanned": 0, "autoLinked": 0, "ambiguous": 0, "unmatched": 0}
    assert (await orchestrator.settings())["company_name"] == "Bolaget AB"


class TestTheCompanyFillWhichIsAnOwnersOrAdminsToMake:
  async def as_role(self, orchestrator: Orchestrator, role: str) -> None:
    await orchestrator.settings(company_name=None, org_number=None, vat_number=None)
    await orchestrator.session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c"), {"r": role, "c": orchestrator.company})
    orchestrator.company_info.answer = COMPANY_CARD

  async def test_says_so_when_a_member_runs_the_import_and_writes_nothing(self, orchestrator: Orchestrator) -> None:
    await self.as_role(orchestrator, "member")
    message = "Bara företagets ägare eller en administratör kan ändra företagsinställningarna."
    assert await orchestrator.run(import_company_info=True) == {
      "companyInfo": {"imported": False},
      "stepErrors": [{"step": "companyInfo", "code": "FORBIDDEN", "message": message}],
    }
    assert (await orchestrator.settings())["company_name"] is None

  async def test_says_so_when_the_write_matched_no_row(self, orchestrator: Orchestrator) -> None:
    await self.as_role(orchestrator, "owner")
    await orchestrator.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": orchestrator.company})
    results = await orchestrator.run(import_company_info=True)
    assert results["companyInfo"] == {"imported": False}
    assert (results["stepErrors"][0]["step"], results["stepErrors"][0]["code"]) == ("companyInfo", "NOT_FOUND")

  async def test_reports_the_import_when_an_owner_runs_it(self, orchestrator: Orchestrator) -> None:
    await self.as_role(orchestrator, "owner")
    assert await orchestrator.run(import_company_info=True) == {"companyInfo": {"imported": True}}
    assert (await orchestrator.settings())["company_name"] == "Bolaget AB"

  async def test_fills_the_empty_facts_and_drops_a_malformed_vat_number(self, orchestrator: Orchestrator) -> None:
    await self.as_role(orchestrator, "owner")
    await orchestrator.settings(org_number="556677-8899")
    card = {**COMPANY_CARD, "organizationNumber": "559900-1122", "fiscalYearStart": "07-01", "address": {"cityName": "Umeå"}}
    orchestrator.company_info.answer = {**card, "vatNumber": "12"}
    await orchestrator.run(import_company_info=True)
    filled = await orchestrator.settings()
    assert (filled["org_number"], filled["vat_number"], filled["fiscal_year_start_month"], filled["city"]) == ("556677-8899", None, 7, "Umeå")
    orchestrator.company_info.answer = {**card, "vatNumber": "se 556677-8899 01"}
    await orchestrator.run(import_company_info=True)
    filled = await orchestrator.settings()
    assert (filled["vat_number"], filled["vat_registered"]) == ("SE556677889901", True)


async def test_runs_the_party_scan_when_asked_and_skips_it_when_the_request_says_so(orchestrator: Orchestrator) -> None:
  await orchestrator.run(suggest_parties=True)
  assert orchestrator.parties.args == [(str(orchestrator.company), str(orchestrator.user_id))]
  await orchestrator.run(suggest_parties=False)
  assert len(orchestrator.parties.calls) == 1
