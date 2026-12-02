"""Ports of src/lib/ai/__tests__/provider.test.ts and config.test.ts.

Accounted chose between Bedrock (hosted), the direct Anthropic API and a BYO OpenAI-compatible endpoint. Fortknox
runs Claude through OpenRouter (PLAN section 1), which takes the place of both Anthropic-family backends, so each
Bedrock/Anthropic case is translated to its OpenRouter counterpart: an OpenRouter key is what AWS keys were, and AWS
or Anthropic keys alone configure nothing.
"""

from collections.abc import Iterator

import pytest
from api.ai.config import get_ai_status, read_ai_config, resolve_tier_model
from api.ai.provider import AiProviderUnsupportedError, ai_credential_prefix, create_ai_client, has_ai_credentials, resolve_ai_provider, to_provider_model_id
from api.settings import settings
from api.tests.platform.ai_fakes import clean_ai_settings


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  with clean_ai_settings(monkeypatch):
    yield


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")


def byo(monkeypatch: pytest.MonkeyPatch, model: str = "google/gemma-4-31B-it") -> None:
  monkeypatch.setattr(settings, "AI_BASE_URL", "https://api.berget.ai/v1")
  monkeypatch.setattr(settings, "AI_API_KEY", "sk-berget-example")
  if model:
    monkeypatch.setattr(settings, "AI_MODEL", model)


def anthropic_family_keys(monkeypatch: pytest.MonkeyPatch) -> None:
  """Accounted's Bedrock and direct-API credentials. Fortknox reads neither."""
  monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
  monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
  monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-example")


# ── provider.test.ts ────────────────────────────────────────────────────────────────────────────────────────────


class TestResolveAiProvider:
  def test_uses_openrouter_when_its_key_is_set(self, hosted: None) -> None:
    assert resolve_ai_provider() == "openrouter"

  def test_an_anthropic_or_aws_key_alone_is_not_a_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # Accounted: the direct API when only an Anthropic key is set. Fortknox has no direct API.
    anthropic_family_keys(monkeypatch)
    assert resolve_ai_provider() == "openrouter"
    assert has_ai_credentials() is False

  def test_prefers_openrouter_when_both_credential_sets_are_present(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert resolve_ai_provider() == "openrouter"

  def test_lets_ai_provider_override_the_credential_based_guess_both_ways(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    assert resolve_ai_provider() == "openai-compatible"
    monkeypatch.setattr(settings, "AI_PROVIDER", "openrouter")
    assert resolve_ai_provider() == "openrouter"

  def test_accepts_ai_provider_case_insensitively_and_trimmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    monkeypatch.setattr(settings, "AI_PROVIDER", "  OpenRouter ")
    assert resolve_ai_provider() == "openrouter"

  def test_ignores_an_unrecognised_ai_provider_rather_than_failing_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    monkeypatch.setattr(settings, "AI_PROVIDER", "bedrock")
    assert resolve_ai_provider() == "openai-compatible"

  def test_falls_back_to_openrouter_when_nothing_is_configured(self) -> None:
    assert resolve_ai_provider() == "openrouter"


class TestHasAiCredentials:
  def test_is_true_for_an_openrouter_key(self, hosted: None) -> None:
    assert has_ai_credentials() is True

  def test_is_false_for_a_blank_openrouter_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # Accounted: a half-configured AWS key pair.
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "   ")
    assert has_ai_credentials() is False

  def test_is_true_for_an_openai_compatible_base_url_with_no_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_BASE_URL", "http://localhost:11434/v1")
    assert has_ai_credentials() is True

  def test_is_false_for_an_anthropic_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-example")
    assert has_ai_credentials() is False

  def test_is_false_when_nothing_is_configured(self) -> None:
    assert has_ai_credentials() is False

  def test_is_false_when_ai_provider_names_a_backend_with_no_key(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    assert has_ai_credentials() is False


class TestCreateAiClient:
  def test_builds_an_openrouter_client_when_its_key_is_set(self, hosted: None) -> None:
    client = create_ai_client()
    assert client.base_url == "https://openrouter.ai/api/v1"
    assert client.headers()["Authorization"] == "Bearer sk-or-v1-example"

  def test_ignores_an_anthropic_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    anthropic_family_keys(monkeypatch)
    assert "Authorization" not in create_ai_client().headers()

  def test_builds_a_keyless_client_when_nothing_is_set(self) -> None:
    # It fails at call time, not at construction: importing AI must not take down a route.
    client = create_ai_client()
    assert client.api_key is None
    assert client.headers()["X-Title"] == "Fortknox"


class TestToProviderModelId:
  def test_passes_the_bare_id_through_for_an_openai_compatible_endpoint(self) -> None:
    assert to_provider_model_id("claude-sonnet-5", "openai-compatible") == "claude-sonnet-5"

  def test_adds_the_anthropic_vendor_prefix_for_openrouter(self) -> None:
    assert to_provider_model_id("claude-sonnet-5", "openrouter") == "anthropic/claude-sonnet-5"

  def test_leaves_an_already_prefixed_id_alone(self) -> None:
    assert to_provider_model_id("anthropic/claude-sonnet-5", "openrouter") == "anthropic/claude-sonnet-5"
    assert to_provider_model_id("openai/gpt-5", "openrouter") == "openai/gpt-5"

  def test_defaults_to_the_settings_resolved_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert to_provider_model_id("claude-sonnet-5") == "claude-sonnet-5"


class TestAiCredentialPrefix:
  def test_returns_only_the_non_secret_openrouter_key_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-SECRETSECRETSECRET")
    prefix = ai_credential_prefix()
    assert prefix == "sk-or-v1"
    assert "SECRET" not in (prefix or "")

  def test_returns_nothing_for_an_openai_compatible_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # Accounted: the AWS access-key-id class prefix. A BYO key has no public prefix to log.
    byo(monkeypatch)
    assert ai_credential_prefix() is None

  def test_returns_none_when_nothing_is_configured(self) -> None:
    assert ai_credential_prefix() is None


# ── config.test.ts ──────────────────────────────────────────────────────────────────────────────────────────────


class TestProviderResolutionWithAnOpenAiCompatibleEndpoint:
  def test_auto_detects_ai_base_url_and_key_when_no_openrouter_key_exists(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert resolve_ai_provider() == "openai-compatible"
    assert has_ai_credentials() is True

  def test_keeps_openrouter_ahead_of_a_byo_endpoint(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert resolve_ai_provider() == "openrouter"

  def test_an_anthropic_key_does_not_outrank_a_byo_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
    anthropic_family_keys(monkeypatch)
    byo(monkeypatch)
    assert resolve_ai_provider() == "openai-compatible"

  def test_honours_ai_provider_openai_compatible_as_the_explicit_escape_hatch(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    assert resolve_ai_provider() == "openai-compatible"

  def test_counts_a_base_url_alone_as_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    monkeypatch.setattr(settings, "AI_BASE_URL", "http://localhost:11434/v1")
    assert has_ai_credentials() is True

  def test_is_not_configured_with_no_base_url_at_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    assert has_ai_credentials() is False

  def test_passes_bare_model_ids_through_untouched(self) -> None:
    assert to_provider_model_id("google/gemma-4-31B-it", "openai-compatible") == "google/gemma-4-31B-it"

  def test_refuses_to_build_a_claude_client_for_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    with pytest.raises(AiProviderUnsupportedError):
      create_ai_client()


class TestResolveTierModelPrecedence:
  def test_defaults_conversation_and_deep_reasoning_to_sonnet_on_openrouter(self, hosted: None) -> None:
    assert resolve_tier_model("assistant") == "claude-sonnet-5"
    assert resolve_tier_model("heavy") == "claude-sonnet-5"

  def test_defaults_the_reading_tiers_extraction_and_cheap_to_haiku_5_5(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Accounted: one bare id (claude-haiku-5-5) on both Anthropic-family backends, and the legacy BEDROCK_HAIKU_MODEL_ID
    # / BEDROCK_MODEL_ID still winning there. OpenRouter writes the id with a dot, and Fortknox reads no BEDROCK_* var.
    for tier in ("extraction", "cheap"):
      assert resolve_tier_model(tier) == "claude-haiku-5.5"  # type: ignore[arg-type]
      assert get_ai_status().models[tier] == "anthropic/claude-haiku-5.5"  # type: ignore[index]
    monkeypatch.setenv("BEDROCK_HAIKU_MODEL_ID", "legacy-cheap")
    monkeypatch.setenv("BEDROCK_MODEL_ID", "legacy-extraction")
    assert resolve_tier_model("cheap") == "claude-haiku-5.5"
    assert resolve_tier_model("extraction") == "claude-haiku-5.5"

  def test_lets_ai_tier_model_beat_ai_model_and_ignores_the_legacy_bedrock_variables(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_MODEL", "generic")
    monkeypatch.setenv("BEDROCK_MODEL_ID", "legacy-extraction")
    monkeypatch.setenv("BEDROCK_SONNET_MODEL_ID", "legacy-assistant")
    monkeypatch.setenv("BEDROCK_OPUS_MODEL_ID", "legacy-heavy")
    assert resolve_tier_model("extraction") == "generic"
    assert resolve_tier_model("assistant") == "generic"
    assert resolve_tier_model("heavy") == "generic"

    monkeypatch.setattr(settings, "AI_EXTRACTION_MODEL", "specific-extraction")
    assert resolve_tier_model("extraction") == "specific-extraction"

  def test_has_no_default_on_an_openai_compatible_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch, "")
    assert resolve_tier_model("extraction") is None
    monkeypatch.setattr(settings, "AI_MODEL", "x")
    assert resolve_tier_model("extraction") == "x"
    monkeypatch.setattr(settings, "AI_EXTRACTION_MODEL", "y")
    assert resolve_tier_model("extraction") == "y"
    assert resolve_tier_model("assistant") == "x"


class TestReadAiConfig:
  def test_reads_the_extraction_output_cap_then_8192(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    assert read_ai_config().extraction_max_tokens == 8192
    monkeypatch.setenv("BEDROCK_MAX_TOKENS", "4000")  # Accounted's legacy name: not read
    assert read_ai_config().extraction_max_tokens == 8192
    monkeypatch.setattr(settings, "AI_EXTRACTION_MAX_TOKENS", "12000")
    assert read_ai_config().extraction_max_tokens == 12000

  def test_ignores_non_positive_or_garbage_token_caps(self, hosted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_EXTRACTION_MAX_TOKENS", "0")
    assert read_ai_config().extraction_max_tokens == 8192
    monkeypatch.setattr(settings, "AI_EXTRACTION_MAX_TOKENS", "lots")
    assert read_ai_config().extraction_max_tokens == 8192
    monkeypatch.setattr(settings, "AI_EXTRACTION_MAX_TOKENS", "-5")
    assert read_ai_config().extraction_max_tokens == 8192
    monkeypatch.setattr(settings, "AI_PDF_MAX_PAGES", "2.9")
    assert read_ai_config().pdf_max_pages == 2

  def test_rasterizes_pdfs_by_default_on_openai_compatible_endpoints(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert read_ai_config().pdf_mode == "rasterize"
    monkeypatch.setattr(settings, "AI_PDF_MODE", "native")
    assert read_ai_config().pdf_mode == "native"

  def test_reads_pdfs_natively_on_openrouter_regardless(self, hosted: None) -> None:
    assert read_ai_config().pdf_mode == "native"

  def test_parses_the_boolean_flags_with_sane_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    assert read_ai_config().vision is True
    assert read_ai_config().strict_json is False
    monkeypatch.setattr(settings, "AI_VISION", "false")
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "1")
    assert read_ai_config().vision is False
    assert read_ai_config().strict_json is True


class TestGetAiStatus:
  def test_is_unconfigured_with_a_reason_when_nothing_is_set(self) -> None:
    status = get_ai_status()
    assert status.configured is False
    assert status.reason == "no_credentials"
    assert status.assistant_available is False

  def test_is_configured_and_assistant_capable_on_openrouter(self, hosted: None) -> None:
    status = get_ai_status()
    assert status.provider == "openrouter"
    assert status.configured is True
    assert status.assistant_available is True
    assert status.capabilities.pdf_native is True
    assert status.models["extraction"] == "anthropic/claude-haiku-5.5"

  def test_is_not_configured_on_a_direct_anthropic_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    status = get_ai_status()
    assert status.provider == "openrouter"
    assert status.configured is False
    assert status.assistant_available is False

  def test_needs_a_model_id_on_an_openai_compatible_endpoint_before_it_counts_as_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch, "")
    status = get_ai_status()
    assert status.configured is False
    assert status.reason == "no_model"

  def test_is_configured_but_not_assistant_capable_on_an_openai_compatible_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    status = get_ai_status()
    assert status.provider == "openai-compatible"
    assert status.configured is True
    assert status.assistant_available is False
    assert status.capabilities.pdf_native is False
    assert status.capabilities.image_input is True
    assert status.models["extraction"] == "google/gemma-4-31B-it"

  def test_reports_ai_vision_false_as_no_image_input(self, monkeypatch: pytest.MonkeyPatch) -> None:
    byo(monkeypatch)
    monkeypatch.setattr(settings, "AI_VISION", "false")
    assert get_ai_status().capabilities.image_input is False
