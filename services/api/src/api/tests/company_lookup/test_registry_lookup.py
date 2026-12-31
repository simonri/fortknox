"""The register lookup core asks for through the extension registry (src/lib/company-lookup/registry-lookup.ts, which Accounted tested only
through the v1 route)."""

from collections.abc import Iterator

import pytest
from api.company_lookup import registry_lookup
from api.company_lookup.registry_lookup import LookupCharge, lookup_company_in_registry
from api.company_lookup.types import LOOKUP_COMPANY_SERVICE
from api.integrations.registry import ExtensionRegistry
from api.integrations.types import Extension
from api.tests.banking.bank_feed_fakes import AsyncSpy

pytestmark = pytest.mark.asyncio

CHARGE: LookupCharge = {"purpose": "mcp_lookup", "subject": "key-1"}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[ExtensionRegistry]:
  registry = ExtensionRegistry()
  monkeypatch.setattr(registry_lookup, "extension_registry", registry)
  registry.register(Extension(id="other", name="Other", version="1.0.0"))
  yield registry
  registry.clear()


async def test_without_a_provider_the_register_is_not_configured(registry: ExtensionRegistry) -> None:
  assert await lookup_company_in_registry("5560125790", CHARGE) == {"status": "unavailable", "reason": "not_configured"}


async def test_the_provider_answers_and_is_told_what_to_charge(registry: ExtensionRegistry) -> None:
  service = AsyncSpy({"status": "not_found"})
  registry.register(Extension(id="provider", name="Provider", version="1.0.0", services={LOOKUP_COMPANY_SERVICE: service}))
  assert await lookup_company_in_registry("5560125790", CHARGE) == {"status": "not_found"}
  assert service.calls == [(("5560125790", CHARGE), {})]


async def test_a_provider_that_raises_is_a_registry_error(registry: ExtensionRegistry) -> None:
  service = AsyncSpy(ValueError("unreadable reply"))
  registry.register(Extension(id="provider", name="Provider", version="1.0.0", services={LOOKUP_COMPANY_SERVICE: service}))
  assert await lookup_company_in_registry("5560125790", CHARGE) == {"status": "unavailable", "reason": "registry_error"}
