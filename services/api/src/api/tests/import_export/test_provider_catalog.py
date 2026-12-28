"""Port of src/extensions/general/arcim-migration/__tests__/provider-catalog.test.ts. Its second list, ARCIM_PROVIDERS, has
no counterpart here: the integration reads the catalog itself."""

from api.migration_providers import connect_routes
from api.migration_providers.provider_catalog import MIGRATION_PROVIDERS, provider_supports_sie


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
