"""Port of src/extensions/general/arcim-migration/__tests__/provider-catalog.test.ts and of
src/lib/providers/__tests__/catalog-token-credentials.test.ts. The first's second list, ARCIM_PROVIDERS, has
no counterpart here: the integration reads the catalog itself."""

from api.migration_providers import connect_routes
from api.migration_providers.provider_catalog import MIGRATION_PROVIDERS, missing_token_credential, provider_supports_sie, token_credentials


def test_is_the_one_list_the_integration_reads() -> None:
  assert connect_routes.MIGRATION_PROVIDERS is MIGRATION_PROVIDERS


def test_names_each_provider_once_with_its_login_and_whether_sie_comes_over_the_api() -> None:
  assert [provider["id"] for provider in MIGRATION_PROVIDERS] == ["fortnox", "visma", "bokio", "bjornlunden", "briox", "wint"]
  assert next(provider for provider in MIGRATION_PROVIDERS if provider["id"] == "visma") == {
    "id": "visma",
    "name": "Visma",
    "authType": "oauth",
    "sieViaApi": False,
  }
  with_sie = [provider["id"] for provider in MIGRATION_PROVIDERS if provider["sieViaApi"]]
  assert with_sie == ["fortnox", "bjornlunden", "briox", "wint"]
  assert with_sie == [provider["id"] for provider in MIGRATION_PROVIDERS if provider_supports_sie(provider["id"])]


class TestTokenCredentials:
  def test_connects_bjorn_lunden_with_the_company_key_alone(self) -> None:
    """BL never issues an API key, so none is asked for."""
    key = "1f0e2d3c-4b5a-4968-8776-655443322110"
    assert token_credentials("bjornlunden") == {"secret": False, "companyId": True}
    assert missing_token_credential("bjornlunden", "", key) is None
    assert missing_token_credential("bjornlunden", "", "") == "companyId"

  def test_asks_bokio_briox_and_wint_for_both_the_secret_and_the_company(self) -> None:
    for provider in ("bokio", "briox", "wint"):
      assert missing_token_credential(provider, "secret", "company") is None
      assert missing_token_credential(provider, "", "company") == "secret"
      assert missing_token_credential(provider, "secret", None) == "companyId"

  def test_keeps_the_token_only_answer_for_providers_without_credentials(self) -> None:
    assert token_credentials("fortnox") == {"secret": True, "companyId": False}
    assert missing_token_credential("visma", None, None) == "secret"
    assert missing_token_credential("unknown", "secret", None) is None

  def test_names_the_credentials_of_every_token_provider(self) -> None:
    for provider in MIGRATION_PROVIDERS:
      assert ("credentials" in provider) is (provider["authType"] == "token"), provider["id"]
