"""Ports of src/app/(public)/privacy/__tests__/ai-and-replay-disclosures.test.ts and the personnummer case of
collections-delivery-disclosures.test.ts (workspace.web.01): the cases that hold a statement on /privacy or /dpa to what
the API and the database do. The wording itself, the recipient list and the web app's side are in
apps/web/src/routes/-legal-disclosures.test.ts and -legal-collections.test.ts."""

import re
import tomllib
from pathlib import Path

import pytest
from api.ai.meter import AiSwitchedOffError, AiUsageRow, with_metering
from api.ai.provider import has_ai_credentials, resolve_ai_provider
from api.ai.types import AiMeter, GenerateTextRequest
from api.companies.data_choices import set_company_data_choice
from api.events.service import TELEMETRY_RETENTION_DAYS
from api.parties import directory
from api.salary.recurring_lines import RECURRING_LINE_LABELS
from api.settings import Settings, settings
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

API = Path(__file__).parents[2]
REPO = Path(__file__).parents[6]
WEB = REPO / "apps/web/src"


def flat(path: str) -> str:
  """The page's source, whitespace folded: JSX wraps prose over many lines."""
  return re.sub(r"\s+", " ", (WEB / path).read_text())


PRIVACY = flat("routes/privacy.tsx")
DPA = flat("routes/dpa.tsx")
RECIPIENTS = flat("lib/legal/subprocessors.ts")


async def columns(session: AsyncSession, table: str) -> set[str]:
  rows = await session.execute(text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"), {"t": table})
  return set(rows.scalars())


async def check(session: AsyncSession, name: str) -> str:
  return (await session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n AND convalidated"), {"n": name})).scalar_one()


async def two_companies_reading(session: AsyncSession) -> directory.PromotionCandidate:
  """The same merchant reading, made independently by two companies."""
  for _ in range(2):
    company = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO counterparty_aliases (company_id, alias_key, sample_text, display_name, kind, source, confidence, band)
        VALUES (:c, 'railway', 'railway', 'Railway', 'merchant', 'model', 0.85, 'link')
      """),
      {"c": company.company_id},
    )
  return directory.PromotionCandidate("railway", "Railway", "merchant", None, "US", None)


class TestAiProviderDisclosuresMatchTheCode:
  def test_has_no_code_path_that_sends_data_to_openai_the_company(self, monkeypatch: pytest.MonkeyPatch) -> None:
    dependencies = tomllib.loads((REPO / "services/api/pyproject.toml").read_text())["project"]["dependencies"]
    assert [d for d in dependencies if "openai" in d.lower()] == []
    calling = [str(p.relative_to(API)) for p in API.rglob("*.py") if "tests" not in p.parts and "api.openai.com" in p.read_text()]
    assert calling == []
    # The openai-compatible provider is only reachable when the operator points AI_BASE_URL somewhere.
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    monkeypatch.setattr(settings, "AI_BASE_URL", "")
    assert resolve_ai_provider() == "openai-compatible"
    assert has_ai_credentials() is False
    assert Settings.model_fields["AI_BASE_URL"].default == ""

  # The pages are Accounted's text, and Accounted ran Claude on Bedrock in the EU. The two cases below are its own
  # checks of that text against the code; they fail here, and strictly: whoever corrects the text or the provider
  # before the pages are published removes the marker (FOLLOWUPS, workspace.web.01).
  @pytest.mark.xfail(strict=True, reason="the recipient list names Amazon Bedrock; Fortknox calls OpenRouter")
  def test_names_the_ai_service_the_code_calls(self) -> None:
    assert Settings.model_fields["OPENROUTER_BASE_URL"].default == "https://openrouter.ai/api/v1"
    assert "OpenRouter" in RECIPIENTS.split("export const RECIPIENTS")[1]

  @pytest.mark.xfail(strict=True, reason="the pages promise that AI calls stay in the EU; nothing in the OpenRouter call pins a region")
  def test_discloses_the_region_the_provider_is_pinned_to(self) -> None:
    assert "datan lämnar inte EU" in PRIVACY
    assert "Anropen görs från eu-north-1 (Stockholm)" in RECIPIENTS
    assert re.search(r"//(eu\.|[^/]*\beu-)", Settings.model_fields["OPENROUTER_BASE_URL"].default)


class TestAnonymisedStatisticsDisclosure:
  """The disclosure is only true as long as what is stored stays as narrow as the prose says: a company, an amount or
  free text in the corpus must fail here rather than quietly turn the published page into a false statement."""

  def test_the_page_claims_the_row_carries_no_company_id_amount_or_free_text(self) -> None:
    assert "Anonymiserad statistik" in PRIVACY
    assert "varken företags-ID, belopp eller fritext" in PRIVACY

  @pytest.mark.asyncio
  async def test_the_corpus_has_no_column_for_a_company_or_an_amount(self, session: AsyncSession) -> None:
    """Accounted's cases "the outcome route writes no company_id and no amount" and "the corpus columns stay the
    anonymous set": the exact column set answers both, whatever the route (agent.api.01) sends."""
    assert await columns(session, "categorize_calibration_samples") == {
      "id",
      "confidence",
      "agreement",
      "model_confidence",
      "source",
      "proposed_account",
      "booked_account",
      "was_correct",
      "created_at",
    }

  @pytest.mark.needs_stub("scripts/backtest-categorize.ts (agent.script.01)")
  def test_evaluation_runs_never_default_to_live_customer_books(self) -> None:
    commands = [p.read_text() for p in (API / "cli").rglob("*.py") if "backtest" in p.read_text()]
    assert commands
    assert any("BACKTEST_COMPANY_IDS" in source and "is_sandbox" in source for source in commands)

  def test_the_counterparty_directory_threshold_and_kinds_are_the_ones_the_pages_state(self) -> None:
    # At least two companies, and only merchants, authorities, banks and payment rails, never private persons.
    assert directory.PROMOTION_MIN_COMPANIES == 2
    assert directory.PROMOTABLE_KINDS == {"merchant", "authority", "bank", "rail"}
    assert "minst två företag" in PRIVACY
    assert "minst två företag" in DPA


class TestPayrollAndRetentionDisclosuresMatchTheCode:
  @pytest.mark.asyncio
  async def test_names_the_special_categories_payroll_actually_stores(self, session: AsyncSession) -> None:
    # Absence types include sick and pregnancy leave (health data) and a union-fee deduction line reveals trade union
    # membership: the DPA must say so instead of claiming no art. 9 data.
    assert "'sick'" in await check(session, "salary_absence_days_absence_type_check")
    assert RECURRING_LINE_LABELS["net_deduction_union"] == "Fackavgift"
    assert "sjukfrånvaro" in DPA
    assert "fackavgift" in DPA
    assert "Kundens anställda" in DPA

  def test_states_the_telemetry_retention_the_cleanup_cron_enforces(self) -> None:
    assert TELEMETRY_RETENTION_DAYS == 180
    assert "180 dagar" in PRIVACY


class TestDataChoicesMatchTheCode:
  @pytest.mark.asyncio
  async def test_the_ai_switch_is_enforced_where_every_model_call_passes(self) -> None:
    class Unreachable:
      async def generate_text(self, request: GenerateTextRequest) -> None:
        raise AssertionError("the model was called")

    async def record(row: AiUsageRow) -> None:
      raise AssertionError("a call was metered")

    async def switched_off(company_id: str) -> bool:
      return True

    with pytest.raises(AiSwitchedOffError):
      await with_metering(Unreachable(), record, switched_off).generate_text(  # type: ignore[arg-type]
        GenerateTextRequest(tier="assistant", prompt="p", max_tokens=10, meter=AiMeter(feature="ask", company_id="co-off"))
      )
    assert "då skickas inget av företagets innehåll till AI-tjänsten" in PRIVACY
    assert "Kunden kan stänga av AI-funktionerna i Tjänsten" in DPA

  @pytest.mark.asyncio
  async def test_pooling_opt_outs_are_left_out_of_the_shared_directory_and_contribution_is_off_by_default(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def none_opted_out(session: AsyncSession, company_ids: list[str]) -> set[str]:
      return set()

    async def one_opted_out(session: AsyncSession, company_ids: list[str]) -> set[str]:
      return {company_ids[0]}

    reading = await two_companies_reading(session)
    monkeypatch.setattr(directory.workspace_service, "companies_with_pooling_off", one_opted_out)
    assert await directory.promote_if_shared(session, reading) is False
    monkeypatch.setattr(directory.workspace_service, "companies_with_pooling_off", none_opted_out)
    assert await directory.promote_if_shared(session, reading) is True

    company = await seed_company(session)
    off = await set_company_data_choice(session, company.company_id, "data:contribution", False, company.user_id)
    assert off["unchanged"] is True
    assert "företagets tolkningar räknas inte in i katalogen" in PRIVACY
    assert "då sparas ingen statistik från företagets bokningar" in PRIVACY
    assert "om inte Kunden har slagit på Bidra med innehåll i Tjänsten" in DPA

  @pytest.mark.needs_stub("src/app/api/agent/categorize/outcome/route.ts (agent.api.01)")
  def test_the_pooling_switch_stops_the_calibration_statistics(self) -> None:
    writers = [p.read_text() for p in (API / "agent").rglob("*.py") if "CategorizeCalibrationSample" in p.read_text()]
    assert writers
    assert all("is_pooling_on(" in source for source in writers)


class TestCollectionsDisclosure:
  @pytest.mark.asyncio
  async def test_claims_customer_personnummer_is_stored_encrypted_only_while_the_ciphertext_check_stands(self, session: AsyncSession) -> None:
    assert "Kundens personnummer sparas inte i dem; det finns krypterat på kunden." in PRIVACY
    assert await check(session, "customers_personal_number_check") == "CHECK (((personal_number IS NULL) OR (personal_number ~ '^[0-9a-f]{76,255}$'::text)))"
