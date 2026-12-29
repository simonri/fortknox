"""Ports of src/extensions/general/arcim-migration/lib/__tests__/{provider-client,oauth-persistence}.test.ts and
__tests__/{provider-client-exchange-company-guard,provider-client-oauth-state,fortnox-document-scopes}.test.ts.

The TS read the tenant boundary and the one-time states off the predicates a mocked query builder was given; here the
rows are real, so each predicate is a row the function must or must not touch."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts import ops
from api.accounts.ops import DbResult
from api.migration_providers import provider_client, provider_oauth
from api.migration_providers.bjornlunden_client import BjornLundenApiError
from api.migration_providers.briox_client import BrioxApiError
from api.migration_providers.consent_tokens import open_consent_token
from api.migration_providers.provider_client import (
  ConsentNotFoundError,
  ProviderCompanyMismatchError,
  ProviderTokenInvalidError,
  bokio_company_id_from,
  consent_holds_tokens,
  consume_handoff,
  consume_oauth_state,
  encrypt_handoff_value,
  exchange_auth_token,
  generate_otc,
  get_auth_url,
  get_consent,
  mint_handoff,
  move_open_logins,
  oauth_state_rejection_reason,
  peek_oauth_state,
  submit_provider_token,
)
from api.migration_providers.provider_errors import BokioApiError
from api.migration_providers.provider_oauth import FORTNOX_DOCUMENT_SCOPES, WintLoginRejectedError, fortnox_consent_scopes
from api.migration_providers.wint_client import WintApiError
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import Fakes, LogSpy, insert_consent, insert_token
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

# Valid org numbers: Spotify AB and Ericsson.
TARGET_ORG, OTHER_ORG = "5560160680", "5567037485"
BOKIO_ID, UNKNOWN_BOKIO_ID = "9b408943-7a1e-47ac-85a7-ac52b2c210d3", "00000000-0000-4000-8000-000000000000"
BRAND = "https://brand-d.accounted.se"


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-personnummer-key")
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-only-handoff-encryption-key")
  monkeypatch.setattr(settings, "FORTNOX_CLIENT_ID", "client-id")
  monkeypatch.setattr(settings, "FORTNOX_CLIENT_SECRET", "client-secret")


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(provider_client, "log", spy)
  return spy


class Stored:
  """What the database holds for one consent."""

  def __init__(self, session: AsyncSession, company: UUID, consent: str) -> None:
    self.session, self.company, self.id = session, str(company), consent

  async def tokens(self) -> dict[str, Any] | None:
    found = await self.session.execute(text("SELECT * FROM provider_consent_tokens WHERE consent_id = :c"), {"c": self.id})
    row = found.mappings().one_or_none()
    return dict(row) if row else None

  async def consent(self) -> tuple[Any, ...]:
    found = await self.session.execute(text("SELECT status, company_name, org_number FROM provider_consents WHERE id = :c"), {"c": self.id})
    return tuple(found.one())

  async def company_number(self, *, company: str | None = None, in_settings: str | None = None) -> None:
    await self.session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company, "c": self.company})
    await self.session.execute(
      text(
        "INSERT INTO company_settings (company_id, user_id, org_number) SELECT id, created_by, :o FROM companies WHERE id = :c "
        + "ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number"
      ),
      {"o": in_settings, "c": self.company},
    )


@pytest_asyncio.fixture
async def stored(session: AsyncSession, company: UUID) -> Stored:
  return Stored(session, company, await insert_consent(session, company, provider="fortnox", status=0))


def opened(tokens: Mapping[str, Any] | None) -> tuple[str, str | None]:
  assert tokens is not None
  refresh = tokens["refresh_token"]
  return open_consent_token(tokens["access_token"]), None if refresh is None else open_consent_token(refresh)


# ── submit_provider_token ────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch, log: LogSpy) -> Fakes:
  fakes = Fakes(monkeypatch)
  for client, method, name in (
    ("_bjorn_lunden_client", "get", "bl_get"),
    ("_bokio_client", "get_company", "bokio_company"),
    ("_wint_client", "get", "wint_get"),
  ):
    fakes.patch(getattr(provider_client, client), method)
    setattr(fakes, name, getattr(fakes, method))
  fakes.patch(provider_oauth, "refresh_bjorn_lunden_token", {"access_token": "bl-app-token", "refresh_token": "", "expires_in": 3600})
  fakes.patch(provider_oauth, "login_wint", {"access_token": "wint-jwt", "refresh_token": "wint-refresh", "expires_in": 900})
  fakes.patch(provider_oauth, "exchange_briox_code", {"access_token": "briox-access", "refresh_token": "briox-refresh", "expires_in": 3600})
  return fakes


async def submit(stored: Stored, provider: str, token: str, account: str | None) -> None:
  await submit_provider_token(stored.session, stored.id, provider, token, account, stored.company)


async def refused(stored: Stored, provider: str, token: str, account: str | None) -> ProviderTokenInvalidError:
  """The verdict on credentials that are refused, which leaves no token behind."""
  with pytest.raises(ProviderTokenInvalidError) as raised:
    await submit(stored, provider, token, account)
  assert await stored.tokens() is None
  return raised.value


def bokio_company(number: str | None = TARGET_ORG, name: str = "Testbolaget AB") -> dict[str, Any]:
  return {"name": name, **({"organizationNumber": number} if number else {})}


@pytest.mark.asyncio
class TestConsentOwnership:
  async def test_another_companys_consent_is_not_found_and_nothing_is_asked_or_written(
    self, session: AsyncSession, user: User, stored: Stored, probes: Fakes
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    for consent, company in ((stored.id, str(other)), (str(uuid4()), stored.company), ("not-a-uuid", stored.company)):
      with pytest.raises(ConsentNotFoundError):
        await submit_provider_token(session, consent, "bokio", "tok", BOKIO_ID, company)
    assert probes.order == []
    assert await stored.tokens() is None

  async def test_stores_the_tokens_of_the_companys_own_consent(self, stored: Stored, probes: Fakes) -> None:
    await stored.company_number(in_settings=TARGET_ORG)
    probes.bokio_company.answer = bokio_company()
    await submit(stored, "bokio", "tok", BOKIO_ID)
    assert opened(await stored.tokens()) == ("tok", None)
    # The consent is accepted only once the migration or the SIE import has run.
    assert await stored.consent() == (0, "Testbolaget AB", TARGET_ORG)


@pytest.mark.asyncio
class TestBokio:
  async def test_refuses_another_companys_token_and_leaves_no_trace_of_it(self, stored: Stored, probes: Fakes) -> None:
    await stored.company_number(in_settings=TARGET_ORG)
    probes.bokio_company.answer = bokio_company(OTHER_ORG, "Någon Annans Bolag AB")
    with pytest.raises(ProviderCompanyMismatchError) as raised:
      await submit(stored, "bokio", "tok", BOKIO_ID)
    error = raised.value
    assert (error.expected_org_number, error.actual_org_number, error.actual_company_name) == (TARGET_ORG, OTHER_ORG, "Någon Annans Bolag AB")
    assert await stored.tokens() is None
    assert await stored.consent() == (0, None, None)

  @pytest.mark.parametrize("held", ["5560160680", "5560160681"])
  async def test_checks_against_a_number_in_settings_alone_and_one_whose_check_digit_fails(self, stored: Stored, probes: Fakes, held: str) -> None:
    await stored.company_number(in_settings=held)
    probes.bokio_company.answer = bokio_company(OTHER_ORG)
    with pytest.raises(ProviderCompanyMismatchError):
      await submit(stored, "bokio", "tok", BOKIO_ID)

  @pytest.mark.parametrize(("held", "reported"), [(TARGET_ORG, "556016-0680"), (None, TARGET_ORG), (TARGET_ORG, None)])
  async def test_connects_on_another_spelling_and_when_either_number_is_missing(
    self, stored: Stored, probes: Fakes, held: str | None, reported: str | None
  ) -> None:
    await stored.company_number(in_settings=held)
    probes.bokio_company.answer = bokio_company(reported)
    await submit(stored, "bokio", "tok", BOKIO_ID)
    assert await stored.tokens() is not None
    # Labelled anyway: seeing which company was linked is what lets the user catch the mistake.
    assert await stored.consent() == (0, "Testbolaget AB", TARGET_ORG if reported else None)

  async def test_an_unknown_company_id_is_its_own_verdict(self, stored: Stored, probes: Fakes) -> None:
    probes.bokio_company.answer = None
    assert (await refused(stored, "bokio", "tok", UNKNOWN_BOKIO_ID)).kind == "company-not-found"

  @pytest.mark.parametrize("pasted", ["556012-5790", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl", f"{BOKIO_ID} {UNKNOWN_BOKIO_ID}"])
  async def test_refuses_a_company_id_without_one_guid_before_asking_bokio(self, stored: Stored, probes: Fakes, pasted: str) -> None:
    assert (await refused(stored, "bokio", "tok", pasted)).kind == "company-id-invalid"
    assert probes.order == []

  async def test_takes_the_guid_out_of_a_pasted_address(self, stored: Stored, probes: Fakes) -> None:
    probes.bokio_company.answer = bokio_company()
    await submit(stored, "bokio", "tok", f" https://app.bokio.se/{BOKIO_ID}/overview ")
    assert probes.bokio_company.args == [("tok", BOKIO_ID)]
    tokens = await stored.tokens()
    assert tokens is not None
    assert tokens["provider_company_id"] == BOKIO_ID

  @pytest.mark.parametrize("status", [401, 403])
  async def test_a_401_or_403_is_invalid_credentials(self, stored: Stored, probes: Fakes, status: int) -> None:
    probes.bokio_company.answer = BokioApiError(f"Bokio API error: {status}", status)
    assert (await refused(stored, "bokio", "tok", BOKIO_ID)).kind == "credentials"

  PLAN = json.dumps({"error": "price_plan_feature_required", "message": "This feature requires a plan with API access"})

  async def test_a_plan_refusal_is_its_own_verdict_and_logs_only_the_status_and_code(self, stored: Stored, probes: Fakes, log: LogSpy) -> None:
    probes.bokio_company.answer = BokioApiError("Bokio API error: 403 Forbidden", 403, self.PLAN)
    assert (await refused(stored, "bokio", "secret-integration-token", BOKIO_ID)).kind == "plan-no-api"
    facts = {"consentId": stored.id, "status": 403, "bokioErrorCode": "price_plan_feature_required"}
    assert log.of("warn") == [("Bokio refused the integration token probe", facts)]

  async def test_any_other_403_stays_invalid_credentials_and_logs_its_code(self, stored: Stored, probes: Fakes, log: LogSpy) -> None:
    body = json.dumps({"code": "forbidden", "message": "The token lacks a required scope"})
    probes.bokio_company.answer = BokioApiError("Bokio API error: 403 Forbidden", 403, body)
    assert (await refused(stored, "bokio", "tok", BOKIO_ID)).kind == "credentials"
    assert log.of("warn")[0][1]["bokioErrorCode"] == "forbidden"

  async def test_a_401_carrying_the_plan_string_is_not_a_plan_refusal(self, stored: Stored, probes: Fakes) -> None:
    probes.bokio_company.answer = BokioApiError("Bokio API error: 401 Unauthorized", 401, self.PLAN)
    assert (await refused(stored, "bokio", "tok", BOKIO_ID)).kind == "credentials"

  async def test_cleans_the_pasted_token_and_id_before_probing_and_storing(self, stored: Stored, probes: Fakes) -> None:
    probes.bokio_company.answer = bokio_company()
    await submit(stored, "bokio", "  Bearer copied-token==\r\n", f"  {BOKIO_ID}  ")
    assert probes.bokio_company.args == [("copied-token==", BOKIO_ID)]
    assert opened(await stored.tokens()) == ("copied-token==", None)

  @pytest.mark.parametrize("status", [400, 503])
  async def test_any_other_status_is_no_verdict_on_the_credentials(self, stored: Stored, probes: Fakes, status: int) -> None:
    probes.bokio_company.answer = BokioApiError(f"Bokio API error: {status}", status)
    with pytest.raises(BokioApiError):
      await submit(stored, "bokio", "tok", BOKIO_ID)
    assert await stored.tokens() is None

  @pytest.mark.parametrize(("token", "account", "kind"), [(" ", BOKIO_ID, "credentials"), ("tok", None, "company-not-found")])
  async def test_requires_both_values(self, stored: Stored, probes: Fakes, token: str, account: str | None, kind: str) -> None:
    assert (await refused(stored, "bokio", token, account)).kind == kind


def test_bokio_company_id_from_reads_one_guid_written_twice_as_one() -> None:
  assert bokio_company_id_from(f"{BOKIO_ID}/{BOKIO_ID.upper()}") == BOKIO_ID.upper()
  assert bokio_company_id_from("") is None


SCOPE_BODY = '{"body":{"status":"FORBIDDEN","message":"Calls to details:READ is out of allowed scope for service provider Arcim "},"statusCodeValue":403}'


@pytest.mark.asyncio
class TestBjornLunden:
  @pytest.mark.parametrize("status", [429, 503, 401])
  async def test_never_blames_the_key_for_a_passing_failure_or_our_own_token(self, stored: Stored, probes: Fakes, status: int) -> None:
    probes.bl_get.answer = BjornLundenApiError(f"Björn Lunden API error: {status}", status)
    with pytest.raises(BjornLundenApiError):
      await submit(stored, "bjornlunden", "client_credentials", "user-key-guid")
    assert await stored.tokens() is None

  @pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
      (500, None, "company-key-not-found"),
      (404, None, "company-key-not-found"),
      (403, SCOPE_BODY, "integration-not-activated"),
      (403, "", "credentials"),
    ],
  )
  async def test_reads_the_probes_refusal(self, stored: Stored, probes: Fakes, status: int, body: str | None, kind: str) -> None:
    probes.bl_get.answer = BjornLundenApiError(f"Björn Lunden API error: {status}", status, body)
    assert (await refused(stored, "bjornlunden", "client_credentials", "user-key-guid")).kind == kind
    # A wrong key answers 500, which the client would otherwise retry.
    assert probes.bl_get.calls == [(("bl-app-token", "user-key-guid", "/details"), {"retry": False})]

  async def test_stores_our_token_with_the_key_and_labels_the_consent(self, stored: Stored, probes: Fakes) -> None:
    probes.bl_get.answer = {"name": " Testbolaget AB "}
    await submit(stored, "bjornlunden", "client_credentials", "user-key-guid")
    tokens = await stored.tokens()
    assert opened(tokens) == ("bl-app-token", None)
    assert tokens is not None
    assert tokens["provider_company_id"] == "user-key-guid"
    assert tokens["token_expires_at"] > datetime.now(UTC) + timedelta(minutes=55)
    assert await stored.consent() == (0, "Testbolaget AB", None)

  async def test_requires_a_key(self, stored: Stored, probes: Fakes) -> None:
    await refused(stored, "bjornlunden", "client_credentials", None)
    assert probes.order == []


@pytest.mark.asyncio
class TestBriox:
  """No TS case reaches Briox's branch."""

  async def test_exchanges_the_application_token_once_and_stores_the_pair(self, stored: Stored, probes: Fakes) -> None:
    await submit(stored, "briox", "app-token", "35649125")
    assert probes.exchange_briox_code.args == [("35649125", "app-token")]
    assert opened(await stored.tokens()) == ("briox-access", "briox-refresh")

  async def test_tells_wrong_credentials_from_a_failing_upstream(self, stored: Stored, probes: Fakes) -> None:
    probes.exchange_briox_code.answer = BrioxApiError("x", 404)
    assert (await refused(stored, "briox", "app-token", "1")).kind == "credentials"
    await refused(stored, "briox", "app-token", None)
    for status in (429, 500):
      probes.exchange_briox_code.answer = BrioxApiError("x", status)
      with pytest.raises(BrioxApiError):
        await submit(stored, "briox", "app-token", "1")


@pytest.mark.asyncio
class TestWint:
  COMPANY = {"Id": 4711, "Name": "Wintbolaget AB", "Org": "556016-0680"}

  async def test_exchanges_the_login_and_stores_the_pair_never_the_login(self, stored: Stored, probes: Fakes) -> None:
    await stored.company_number(in_settings=TARGET_ORG)
    probes.wint_get.answer = self.COMPANY
    await submit(stored, "wint", "hemligt", " user@bolag.se ")
    assert probes.login_wint.args == [("user@bolag.se", "hemligt")]
    tokens = await stored.tokens()
    assert opened(tokens) == ("wint-jwt", "wint-refresh")
    assert tokens is not None
    assert (tokens["provider"], tokens["provider_company_id"]) == ("wint", "4711")
    assert not any(secret in str(tokens) for secret in ("wint-jwt", "user@bolag.se", "hemligt"))
    assert await stored.consent() == (0, "Wintbolaget AB", TARGET_ORG)

  async def test_rejects_a_login_wint_refused(self, stored: Stored, probes: Fakes) -> None:
    probes.login_wint.answer = WintLoginRejectedError("WrongUsernameOrPassword")
    assert "WrongUsernameOrPassword" in str(await refused(stored, "wint", "fel-lösenord", "user@bolag.se"))
    probes.login_wint.answer = WintApiError("WINT login failed: 400", 400)
    assert "HTTP 400" in str(await refused(stored, "wint", "fel-lösenord", "user@bolag.se"))

  @pytest.mark.parametrize("mail", [None, "kund-1"])
  async def test_requires_a_login_mail(self, stored: Stored, probes: Fakes, mail: str | None) -> None:
    await refused(stored, "wint", "lösenord", mail)
    assert probes.order == []

  async def test_refuses_another_companys_login(self, stored: Stored, probes: Fakes) -> None:
    await stored.company_number(company=OTHER_ORG)
    probes.wint_get.answer = self.COMPANY
    with pytest.raises(ProviderCompanyMismatchError) as raised:
      await submit(stored, "wint", "hemligt", "user@bolag.se")
    assert raised.value.actual_org_number == TARGET_ORG
    assert await stored.tokens() is None
    assert await stored.consent() == (0, None, None)

  async def test_a_passing_failure_is_no_verdict(self, stored: Stored, probes: Fakes) -> None:
    probes.login_wint.answer = WintApiError("WINT login failed: 503", 503)
    with pytest.raises(WintApiError):
      await submit(stored, "wint", "hemligt", "user@bolag.se")


# ── exchange_auth_token ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def exchange(monkeypatch: pytest.MonkeyPatch, log: LogSpy) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_oauth, "exchange_fortnox_code", {"access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600})
  fakes.patch(provider_client, "fetch_company_info_direct")
  return fakes


async def exchanged(stored: Stored) -> None:
  await exchange_auth_token(stored.session, stored.id, "fortnox", "code", "https://cb")


@pytest.mark.asyncio
class TestExchangeAuthToken:
  async def test_refuses_tokens_for_another_company_and_stores_nothing(self, stored: Stored, exchange: Fakes) -> None:
    await stored.company_number(company="556016-0680")
    exchange.fetch_company_info_direct.answer = {"companyName": "Annat Bolag AB", "organizationNumber": "556703-7485"}
    with pytest.raises(ProviderCompanyMismatchError) as raised:
      await exchanged(stored)
    error = raised.value
    assert (error.expected_org_number, error.actual_org_number, error.actual_company_name) == (TARGET_ORG, OTHER_ORG, "Annat Bolag AB")
    assert await stored.tokens() is None
    assert await stored.consent() == (0, None, None)

  async def test_stores_the_tokens_sealed_and_records_whose_company_they_open(self, stored: Stored, exchange: Fakes) -> None:
    await stored.company_number(company="556016-0680")
    exchange.fetch_company_info_direct.answer = {"companyName": "Rätt Bolag AB", "organizationNumber": TARGET_ORG}
    await exchanged(stored)
    [(config, code)] = exchange.exchange_fortnox_code.args
    assert (config.client_id, config.redirect_uri, code) == ("client-id", "https://cb", "code")
    # The company is asked with the fresh token.
    assert exchange.fetch_company_info_direct.args == [("fortnox", "access-1")]
    tokens = await stored.tokens()
    assert opened(tokens) == ("access-1", "refresh-1")
    assert "access-1" not in str(tokens)
    assert (await stored.consent())[::2] == (1, TARGET_ORG)

  async def test_records_the_number_when_the_company_has_none(self, stored: Stored, exchange: Fakes) -> None:
    exchange.fetch_company_info_direct.answer = {"companyName": "Bolag AB", "organizationNumber": "556016-0680"}
    await exchanged(stored)
    assert (await stored.consent())[::2] == (1, TARGET_ORG)

  @pytest.mark.parametrize("info", [{"companyName": "Namnlöst AB"}, None, RuntimeError("403 forbidden")])
  async def test_connects_without_an_identity_when_the_provider_reports_none(self, stored: Stored, exchange: Fakes, info: Any) -> None:
    await stored.company_number(company=TARGET_ORG)
    exchange.fetch_company_info_direct.answer = info
    await exchanged(stored)
    assert await stored.tokens() is not None
    assert (await stored.consent())[::2] == (1, None)

  async def test_a_renewed_login_keeps_the_identity_already_recorded(self, session: AsyncSession, company: UUID, exchange: Fakes) -> None:
    stored = Stored(session, company, await insert_consent(session, company, provider="fortnox", org_number=TARGET_ORG))
    await insert_token(session, stored.id)
    await exchanged(stored)
    assert opened(await stored.tokens()) == ("access-1", "refresh-1")
    assert (await stored.consent())[2] == TARGET_ORG

  async def test_does_not_accept_the_consent_when_the_tokens_were_not_stored(self, stored: Stored, exchange: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(_session: AsyncSession, _row: Any) -> DbResult:
      return DbResult(rows=[], error=DBAPIError("write failed", None, Exception("write failed")))

    monkeypatch.setattr(provider_client, "save_consent_tokens", failing)
    with pytest.raises(RuntimeError, match="could not be saved"):
      await exchanged(stored)
    assert (await stored.consent())[0] == 0

  async def test_refuses_a_provider_without_oauth(self, stored: Stored) -> None:
    with pytest.raises(ValueError, match="OAuth exchange not supported for provider: bokio"):
      await exchange_auth_token(stored.session, stored.id, "bokio", "code", "https://cb")
    with pytest.raises(ValueError, match="OAuth is not supported for provider: bokio"):
      await get_auth_url("bokio", "state", "https://cb")


# ── The Fortnox document scopes ──────────────────────────────────────────────────────────────────────────────────


def query_of(url: str) -> dict[str, str]:
  return {key: value for key, [value] in parse_qs(urlsplit(url).query).items()}


@pytest.mark.asyncio
class TestDocumentScopesAreOptIn:
  async def test_leaves_them_out_of_the_ordinary_connect_url(self) -> None:
    query = query_of(await get_auth_url("fortnox", "state-1", "https://cb.test"))
    assert query["scope"].split(" ") == fortnox_consent_scopes()
    assert set(FORTNOX_DOCUMENT_SCOPES).isdisjoint(query["scope"].split(" "))
    assert (query["state"], query["redirect_uri"], query["client_id"]) == ("state-1", "https://cb.test", "client-id")

  async def test_adds_them_to_every_base_scope_when_asked(self) -> None:
    scopes = query_of(await get_auth_url("fortnox", "state-2", "https://cb.test", document_scopes=True))["scope"].split(" ")
    # The callback overwrites the consent's tokens in place: without the base scopes the migration loses the ledger.
    assert scopes == [*fortnox_consent_scopes(), *FORTNOX_DOCUMENT_SCOPES]
    assert len(set(scopes)) == len(scopes)

  async def test_visma_gets_its_own_login(self) -> None:
    url = await get_auth_url("visma", "state-3", "https://cb.test")
    assert url.startswith("https://identity.vismaonline.com/connect/authorize?")
    assert query_of(url)["state"] == "state-3"


# ── OAuth states ─────────────────────────────────────────────────────────────────────────────────────────────────


async def insert_state(stored: Stored, user: UUID | None, code: str = "state-token", *, expires_in: int = 60, **values: Any) -> str:
  row = {"code": code, "consent_id": stored.id, "user_id": user, "expires_at": datetime.now(UTC) + timedelta(seconds=expires_in), **values}
  columns = list(row)
  await stored.session.execute(text(f"INSERT INTO provider_otc ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)})"), row)
  return code


async def state_row(stored: Stored, code: str = "state-token") -> dict[str, Any] | None:
  found = (await stored.session.execute(text("SELECT * FROM provider_otc WHERE code = :c"), {"c": code})).mappings().one_or_none()
  return dict(found) if found else None


DEAD: dict[str, dict[str, Any]] = {
  "used": {"used_at": datetime(2026, 1, 1, tzinfo=UTC)},
  "expired": {"expires_in": -60},
  "a handoff holding a code": {"provider_code": "v1:sealed"},
  "a handoff holding an error": {"provider_error": "v1:sealed"},
}
"""A row no callback can use as a state."""


async def without_consent(session: AsyncSession, statement: Any, params: Any = None) -> DbResult:
  """attempt(), for a consent that went away between the two statements."""
  return DbResult(rows=[]) if "FROM provider_consents" in statement else await ops.attempt(session, statement, params)


@pytest.fixture
def broken(monkeypatch: pytest.MonkeyPatch) -> None:
  """Every statement of the module is refused by the database."""

  async def failing(_session: AsyncSession, _statement: Any, _params: Any = None) -> DbResult:
    return DbResult(rows=[], error=DBAPIError("boom", None, Exception("boom")))

  monkeypatch.setattr(provider_client, "attempt", failing)


@pytest.mark.asyncio
class TestOAuthStates:
  async def test_a_consumed_state_answers_its_flow_from_the_stored_rows_once(self, stored: Stored, user: User) -> None:
    await insert_state(stored, user.id, origin=BRAND)
    flow = {"consentId": stored.id, "provider": "fortnox", "companyId": stored.company, "userId": str(user.id), "origin": BRAND}
    assert await consume_oauth_state(stored.session, "state-token") == flow
    row = await state_row(stored)
    assert row is not None
    assert row["used_at"] is not None
    assert await consume_oauth_state(stored.session, "state-token") is None

  async def test_a_peek_answers_the_same_flow_and_spends_nothing(self, stored: Stored, user: User) -> None:
    await insert_state(stored, user.id, origin=BRAND)
    before = await state_row(stored)
    first = await peek_oauth_state(stored.session, "state-token")
    assert first is not None
    assert await peek_oauth_state(stored.session, "state-token") == first
    assert await state_row(stored) == before
    assert await consume_oauth_state(stored.session, "state-token") == first

  @pytest.mark.parametrize("why", DEAD)
  @pytest.mark.parametrize("read", [consume_oauth_state, peek_oauth_state])
  async def test_neither_sees_a_dead_row(self, stored: Stored, user: User, read: Any, why: str) -> None:
    await insert_state(stored, user.id, **DEAD[why])
    before = await state_row(stored)
    assert await read(stored.session, "state-token") is None
    assert await state_row(stored) == before

  @pytest.mark.parametrize("read", [consume_oauth_state, peek_oauth_state])
  async def test_neither_sees_a_forged_state(self, stored: Stored, read: Any) -> None:
    assert await read(stored.session, "forged-token") is None

  async def test_reports_no_user_for_a_row_from_before_the_initiator(self, stored: Stored) -> None:
    await insert_state(stored, None)
    flow = await consume_oauth_state(stored.session, "state-token")
    assert flow is not None
    assert (flow["userId"], flow["origin"]) == (None, None)

  @pytest.mark.parametrize("read", [consume_oauth_state, peek_oauth_state])
  async def test_neither_survives_its_consent(self, stored: Stored, user: User, monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    """The foreign key deletes the state with the consent; a consent gone between the two statements reads the same."""
    await insert_state(stored, user.id)
    monkeypatch.setattr(provider_client, "attempt", without_consent)
    assert await read(stored.session, "state-token") is None

  @pytest.mark.usefixtures("broken")
  @pytest.mark.parametrize("read", [consume_oauth_state, peek_oauth_state])
  async def test_a_failed_statement_is_no_state(self, session: AsyncSession, read: Any) -> None:
    assert await read(session, "state-token") is None

  async def test_minted_states_live_ten_minutes_and_remember_who_asked(self, stored: Stored, user: User) -> None:
    before = datetime.now(UTC)
    minted = await generate_otc(stored.session, stored.id, str(user.id), BRAND)
    row = await state_row(stored, minted["code"])
    assert row is not None
    assert (str(row["consent_id"]), row["user_id"], row["origin"]) == (stored.id, user.id, BRAND)
    assert before + timedelta(minutes=10) <= row["expires_at"] <= datetime.now(UTC) + timedelta(minutes=10)
    assert abs(datetime.fromisoformat(minted["expiresAt"]) - row["expires_at"]) < timedelta(milliseconds=1)


@pytest.mark.asyncio
class TestMoveOpenLogins:
  async def test_moves_only_the_states_a_callback_could_still_use(self, session: AsyncSession, company: UUID, stored: Stored, user: User) -> None:
    newer = await insert_consent(session, company, status=0)
    await insert_state(stored, user.id, "live", origin=BRAND)
    for code, values in DEAD.items():
      await insert_state(stored, user.id, code, **values)
    assert await move_open_logins(session, [stored.id, str(uuid4())], newer) == 1
    row = await state_row(stored, "live")
    assert row is not None
    # Only the consent it resolves to changes.
    assert (str(row["consent_id"]), row["user_id"], row["origin"], row["used_at"]) == (newer, user.id, BRAND, None)
    for code in DEAD:
      dead = await state_row(stored, code)
      assert dead is not None
      assert str(dead["consent_id"]) == stored.id

  async def test_touches_nothing_without_earlier_attempts(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fakes = Fakes(monkeypatch)
    fakes.patch(provider_client, "attempt")
    assert await move_open_logins(session, [], "consent-new") == 0
    assert fakes.order == []

  @pytest.mark.usefixtures("broken")
  async def test_a_failed_move_moves_nothing(self, session: AsyncSession, log: LogSpy) -> None:
    assert await move_open_logins(session, ["consent-1"], "consent-new") == 0
    assert [message for message, _ in log.of("warn")] == ["open provider logins could not be moved to the new connect"]


@pytest.mark.asyncio
class TestConsentHoldsTokens:
  async def test_reads_the_consents_own_token_row(self, session: AsyncSession, company: UUID, stored: Stored) -> None:
    await insert_token(session, await insert_consent(session, company))
    assert not await consent_holds_tokens(session, stored.id)
    await insert_token(session, stored.id)
    assert await consent_holds_tokens(session, stored.id)

  @pytest.mark.usefixtures("broken")
  async def test_a_failed_read_is_false(self, session: AsyncSession) -> None:
    assert not await consent_holds_tokens(session, "consent-1")


@pytest.mark.asyncio
class TestRejectionReason:
  @pytest.mark.parametrize(
    ("reason", "values"),
    [
      ("used", DEAD["used"]),
      ("used", {**DEAD["used"], "expires_in": -60}),
      ("expired", DEAD["expired"]),
      ("handoff", DEAD["a handoff holding a code"]),
      ("handoff", DEAD["a handoff holding an error"]),
      ("unknown", {}),
    ],
  )
  async def test_sorts_a_dead_state_and_writes_nothing(self, stored: Stored, user: User, reason: str, values: dict[str, Any]) -> None:
    await insert_state(stored, user.id, **values)
    before = await state_row(stored)
    assert await oauth_state_rejection_reason(stored.session, "state-token") == reason
    assert await state_row(stored) == before

  async def test_no_row_is_unknown(self, session: AsyncSession) -> None:
    assert await oauth_state_rejection_reason(session, "dead-token") == "unknown"

  @pytest.mark.usefixtures("broken")
  async def test_a_failed_lookup_is_unknown(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await oauth_state_rejection_reason(session, "dead-token") == "unknown"
    Fakes(monkeypatch).patch(provider_client, "attempt", RuntimeError("unavailable"))
    assert await oauth_state_rejection_reason(session, "dead-token") == "unknown"


# ── White-label handoff ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestHandoff:
  @pytest.mark.parametrize("answer", [{"provider_code": "auth-code"}, {"provider_error": "access denied"}])
  async def test_mints_a_fresh_two_minute_row_that_holds_the_answer_encrypted(self, stored: Stored, user: User, answer: dict[str, str]) -> None:
    before = datetime.now(UTC)
    minted = [await mint_handoff(stored.session, stored.id, str(user.id), BRAND, **answer) for _ in range(2)]
    assert minted[0]["code"] != minted[1]["code"]
    assert len(minted[0]["code"]) == 43
    row = await state_row(stored, minted[0]["code"])
    assert row is not None
    assert before + timedelta(minutes=2) <= row["expires_at"] <= datetime.now(UTC) + timedelta(minutes=2)
    assert (str(row["consent_id"]), row["user_id"], row["origin"]) == (stored.id, user.id, BRAND)
    [(column, value)] = answer.items()
    assert {name: (row[name] or "").startswith("v1:") for name in ("provider_code", "provider_error")} == {
      name: name == column for name in ("provider_code", "provider_error")
    }
    assert value not in str(row)
    assert await consume_handoff(stored.session, minted[0]["code"], BRAND) == {
      "consentId": stored.id,
      "provider": "fortnox",
      "companyId": stored.company,
      "userId": str(user.id),
      "origin": BRAND,
      "providerCode": answer.get("provider_code"),
      "providerError": answer.get("provider_error"),
    }

  async def test_only_the_origin_it_was_minted_for_claims_it_and_only_once(self, stored: Stored, user: User) -> None:
    code = (await mint_handoff(stored.session, stored.id, str(user.id), BRAND, provider_code="stored-code"))["code"]
    assert await consume_handoff(stored.session, code, "https://other.example") is None
    assert await state_row(stored, code) is not None
    claimed = await consume_handoff(stored.session, code, BRAND)
    assert claimed is not None
    assert claimed["providerCode"] == "stored-code"
    assert await state_row(stored, code) is None
    assert await consume_handoff(stored.session, code, BRAND) is None

  @pytest.mark.parametrize("values", [{"expires_in": -1, "provider_code": "v1:x"}, {"used_at": datetime(2026, 1, 1, tzinfo=UTC), "provider_code": "v1:x"}, {}])
  async def test_leaves_an_expired_used_or_plain_state_row_alone(self, stored: Stored, user: User, values: dict[str, Any]) -> None:
    await insert_state(stored, user.id, origin=BRAND, **values)
    assert await consume_handoff(stored.session, "state-token", BRAND) is None
    assert await state_row(stored) is not None

  @pytest.mark.usefixtures("broken")
  async def test_fails_closed_when_the_database_does(self, session: AsyncSession) -> None:
    assert await consume_handoff(session, "token", BRAND) is None
    with pytest.raises(RuntimeError, match="Failed to mint OAuth handoff"):
      await mint_handoff(session, "consent-1", "user-1", BRAND, provider_code="code")

  async def test_does_not_survive_its_consent(self, stored: Stored, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    code = (await mint_handoff(stored.session, stored.id, str(user.id), BRAND, provider_code="stored-code"))["code"]
    monkeypatch.setattr(provider_client, "attempt", without_consent)
    assert await consume_handoff(stored.session, code, BRAND) is None

  async def test_rejects_unencrypted_or_foreign_credentials_after_deleting_the_row(self, stored: Stored, user: User) -> None:
    for code, sealed in (("plain", "plaintext-code"), ("swapped", encrypt_handoff_value("x", "another context"))):
      await insert_state(stored, user.id, code, origin=BRAND, provider_code=sealed)
      assert await consume_handoff(stored.session, code, BRAND) is None
      assert await state_row(stored, code) is None


@pytest.mark.asyncio
class TestGetConsent:
  async def test_answers_the_owning_company_alone(self, session: AsyncSession, user: User, company: UUID) -> None:
    consent = await insert_consent(session, company, org_number="5566778899", company_name="Test AB")
    assert await get_consent(session, consent, str(company)) == {
      "id": consent,
      "name": "gnubok-migration",
      "provider": "fortnox",
      "status": 1,
      "orgNumber": "5566778899",
      "companyName": "Test AB",
    }
    other = await make_company(session, user, name="Other AB", active=False)
    messages = []
    for asked, owner in ((consent, str(other)), (str(uuid4()), str(company))):
      with pytest.raises(ConsentNotFoundError) as raised:
        await get_consent(session, asked, owner)
      messages.append(str(raised.value))
    # A foreign consent answers like one that does not exist.
    assert messages == ["Consent not found"] * 2
