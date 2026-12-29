"""Port of src/extensions/general/arcim-migration/__tests__/provider-client-source-identity.test.ts: the durable source
identity create_provider_migration_job requires, filled for consents connected before the exchange recorded it. It comes
from what the credentials open, behind the exchange's mismatch guard, never from the company's own number."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.migration_providers import provider_client
from api.migration_providers.provider_client import ProviderCompanyMismatchError, ensure_consent_source_identity
from api.tests.import_export.arcim import Fakes, LogSpy, ProviderApiError, insert_consent, insert_token, visma_module_refusal
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Both pass normalize_org_number's Luhn check.
TARGET_ORG, OTHER_ORG = "5560160680", "5567037485"


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(provider_client, "log", spy)
  return spy


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, log: LogSpy) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent", {"consent": {}, "accessToken": "access-1"})
  fakes.patch(provider_client, "fetch_company_info_direct")
  return fakes


async def consent_of(session: AsyncSession, company: UUID, provider: str, *, org_number: str | None = None, account: str | None = None) -> str:
  consent = await insert_consent(session, company, provider=provider, org_number=org_number)
  await insert_token(session, consent, provider)
  await session.execute(text("UPDATE provider_consent_tokens SET provider_company_id = :a WHERE consent_id = :c"), {"a": account, "c": consent})
  return consent


async def stored(session: AsyncSession, consent: str) -> str | None:
  return (await session.execute(text("SELECT org_number FROM provider_consents WHERE id = :c"), {"c": consent})).scalar_one()


async def set_company_number(session: AsyncSession, company: UUID, number: str) -> None:
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": number, "c": company})


async def ensure(session: AsyncSession, company: UUID, consent: str) -> str:
  return await ensure_consent_source_identity(session, str(company), consent)


class TestEnsureConsentSourceIdentity:
  async def test_leaves_a_consent_with_an_org_number_alone_and_calls_no_provider(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent = await consent_of(session, company, "bokio", org_number="556016-0680")
    assert await ensure(session, company, consent) == "present"
    assert fakes.order == []
    assert await stored(session, consent) == "556016-0680"

  async def test_treats_a_provider_tenant_id_as_an_identity_like_the_rpc_does(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent = await consent_of(session, company, "briox", account="acct-9")
    assert await ensure(session, company, consent) == "present"
    assert fakes.order == []
    assert await stored(session, consent) is None

  async def test_fills_the_org_number_from_the_provider(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    await set_company_number(session, company, "556016-0680")
    consent = await consent_of(session, company, "fortnox")
    fakes.fetch_company_info_direct.answer = {"companyName": "Bolag AB", "organizationNumber": "556016-0680"}
    assert await ensure(session, company, consent) == "filled"
    assert await stored(session, consent) == TARGET_ORG
    assert fakes.resolve_consent.args == [(str(company), consent)]
    assert fakes.fetch_company_info_direct.args == [("fortnox", "access-1", None)]

  async def test_fills_a_12_digit_number_even_when_the_company_has_none(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent = await consent_of(session, company, "visma", org_number="", account="")
    fakes.fetch_company_info_direct.answer = {"companyName": "Bolag AB", "organizationNumber": "16556016-0680"}
    assert await ensure(session, company, consent) == "filled"
    assert await stored(session, consent) == TARGET_ORG

  async def test_refuses_credentials_that_open_a_different_company_and_records_nothing(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    await set_company_number(session, company, TARGET_ORG)
    consent = await consent_of(session, company, "fortnox")
    fakes.fetch_company_info_direct.answer = {"companyName": "Annat Bolag AB", "organizationNumber": OTHER_ORG}
    with pytest.raises(ProviderCompanyMismatchError) as raised:
      await ensure(session, company, consent)
    assert (raised.value.expected_org_number, raised.value.actual_org_number, raised.value.actual_company_name) == (TARGET_ORG, OTHER_ORG, "Annat Bolag AB")
    assert await stored(session, consent) is None

  async def test_never_invents_an_identity_when_the_provider_reports_no_valid_number(
    self, session: AsyncSession, company: UUID, fakes: Fakes, log: LogSpy
  ) -> None:
    consent = await consent_of(session, company, "fortnox")
    fakes.fetch_company_info_direct.answer = {"companyName": "Bolag AB", "organizationNumber": "123"}
    assert await ensure(session, company, consent) == "unavailable"
    assert await stored(session, consent) is None
    assert log.of("warn") == [("provider reported no valid org number; source identity not filled", {"provider": "fortnox", "consentId": consent})]

  async def test_is_unavailable_without_raising_when_the_provider_cannot_be_reached(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    consent = await consent_of(session, company, "fortnox")
    fakes.resolve_consent.answer = ProviderApiError("expired", 401)
    assert await ensure(session, company, consent) == "unavailable"
    assert await stored(session, consent) is None

  async def test_raises_a_subscription_refusal_so_the_register_fetch_answers_with_it(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    """2026-11-05: a Visma company without an active API module read "Importen kunde inte fortsätta" at its register fetch."""
    refusal = visma_module_refusal()
    fakes.fetch_company_info_direct.answer = refusal
    with pytest.raises(ProviderApiError) as raised:
      await ensure(session, company, await consent_of(session, company, "visma"))
    assert raised.value is refusal

  async def test_logs_an_opaque_refusal_with_the_providers_status_and_body(self, session: AsyncSession, company: UUID, fakes: Fakes, log: LogSpy) -> None:
    consent = await consent_of(session, company, "visma")
    body = '{"ErrorCode":4001,"DeveloperErrorMessage":"Forbidden"}'
    fakes.fetch_company_info_direct.answer = ProviderApiError("Visma API error: 403 Forbidden", 403, body)
    assert await ensure(session, company, consent) == "unavailable"
    facts: dict[str, Any] = {"provider": "visma", "consentId": consent, "reason": "Visma API error: 403 Forbidden", "status": 403, "body": body}
    assert log.of("warn") == [("provider company information unavailable; source identity not filled", facts)]

  async def test_does_nothing_for_a_foreign_consent_or_one_without_tokens(self, session: AsyncSession, company: UUID, fakes: Fakes) -> None:
    assert await ensure(session, uuid4(), await consent_of(session, company, "fortnox")) == "unavailable"
    assert await ensure(session, company, await insert_consent(session, company)) == "unavailable"
    assert fakes.order == []
