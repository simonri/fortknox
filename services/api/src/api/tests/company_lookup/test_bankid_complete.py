"""POST /bankid/complete, /start, /poll and /cancel (port of src/extensions/general/tic/__tests__/bankid-complete.test.ts).

The service client's queue is the real database here, and the magic link the browser got is the exchange's one-time token."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from api.auth.bankid import decrypt_personal_number, hash_personal_number
from api.auth.identity import IdentityError
from api.common import logger
from api.common.port_stub import PortStub
from api.company_lookup.tic import bankid_routes, session_exchange
from api.company_lookup.tic.bankid_confirmation_mail import BankIdConfirmationMail
from api.company_lookup.tic.bankid_flow_cookie import BANKID_FLOW_ID_HEADER
from api.company_lookup.tic.bankid_flow_result import open_bankid_result, seal_bankid_result
from api.company_lookup.tic.session_exchange import SignedAssertionExchange, bankid_session_exchange
from api.company_lookup.tic.tic_types import TICAPIError
from api.settings import settings
from api.tests.banking.enable_banking_harness import body_of
from api.tests.company_lookup.bankid_harness import (
  ANNA,
  FAKE_TOKEN,
  TEST_FLOW_ID,
  BankIdHarness,
  clears_flow,
  flow_headers,
  now_ms,
  reissued_cookie,
  reissued_flow,
  tic_session,
)
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import text
from starlette.responses import Response
from structlog.testing import capture_logs

FRESH = {"email": "fresh@example.com"}
COLLECT_REFUSED = AssertionError("collect must not be called")
STALE_TAB = {BANKID_FLOW_ID_HEADER: "stale-flow"}


async def signup(bankid: BankIdHarness, body: Any = FRESH, **headers: str) -> Response:
  return await bankid.call("/bankid/complete", body, headers={**flow_headers("signup"), **headers})


async def login(bankid: BankIdHarness, **headers: str) -> Response:
  return await bankid.call("/bankid/complete", headers={**flow_headers("login"), **headers})


def created_sub(bankid: BankIdHarness, email: str = "fresh@example.com") -> str:
  return next(user.sub for user in bankid.idp.users.values() if user.email == email)


@pytest.mark.asyncio
class TestSignupAccountExists:
  """The CWE-287 regression: a BankID signup never links itself to an existing account."""

  async def test_answers_409_and_does_nothing_when_the_email_is_registered(self, bankid: BankIdHarness) -> None:
    await bankid.account("victim@example.com", link=None)
    bankid.idp.fail["create_user"] = IdentityError("The user already exists.", code="email_exists", status=409)
    response = await signup(bankid, {"email": "victim@example.com"})
    assert response.status_code == 409
    assert body_of(response)["error"] == "account_exists"
    assert "data" not in body_of(response)
    assert bankid.provider_calls("update_user") == bankid.provider_calls("delete_user") == []
    assert await bankid.identities() == await bankid.spent() == bankid.mail.calls == bankid.exchange.minted == []

  async def test_keeps_the_flow_so_the_address_can_be_corrected(self, bankid: BankIdHarness) -> None:
    bankid.idp.fail["create_user"] = IdentityError("The user already exists.", code="email_exists", status=409)
    response = await signup(bankid, {"email": "taken@example.com"})
    assert response.status_code == 409
    assert not clears_flow(response)

  async def test_answers_500_for_any_other_refusal(self, bankid: BankIdHarness) -> None:
    bankid.idp.fail["create_user"] = IdentityError("boom", code="unexpected_failure", status=500)
    response = await signup(bankid)
    assert (response.status_code, body_of(response)["error"]) == (500, "internal_error")
    assert await bankid.identities() == bankid.exchange.minted == []


@pytest.mark.asyncio
class TestSignup:
  async def test_creates_an_unverified_account_with_a_pending_identity_and_no_session(self, bankid: BankIdHarness) -> None:
    response = await signup(bankid, {"email": "Fresh@Example.com "}, **{"x-forwarded-host": "app.example.test"})
    assert response.status_code == 200
    assert body_of(response) == {"data": {"status": "confirmation_sent", "email": "fresh@example.com"}}
    assert bankid.exchange.minted == []

    created = bankid.idp.users[created_sub(bankid)]
    assert created.email_verified is False
    assert created.app_metadata == {"bankid_pending": True, "has_password": False}
    assert created.user_metadata == {"full_name": "Anna Andersson"}
    (identity,) = await bankid.identities()
    assert identity["email_verified_at"] is None
    assert identity["personal_number_hash"] == hash_personal_number(ANNA["personalNumber"])
    assert decrypt_personal_number(identity["personal_number_enc"]) == ANNA["personalNumber"]
    assert (identity["given_name"], identity["surname"]) == ("Anna", "Andersson")
    user = (
      await bankid.session.execute(
        text("SELECT u.auth0_sub, u.email_verified, p.full_name FROM users u JOIN profiles p ON p.id = u.id WHERE u.id = :u"), {"u": identity["user_id"]}
      )
    ).one()
    assert tuple(user) == (created.sub, False, "Anna Andersson")

    assert bankid.mail.calls == [((), {"sub": created.sub, "email": "fresh@example.com", "host": "app.example.test"})]
    assert bankid.provider_calls("delete_user") == []

  async def test_the_provider_alone_knows_the_password(self, bankid: BankIdHarness) -> None:
    """The TS generated it at the call site; here the provider's create_user does (test_generated_password covers the generator), and nothing
    after it writes one: a password write stamps last_password_reset, which reads as an adopted account."""
    await signup(bankid)
    assert bankid.provider_calls("create_user") == [("fresh@example.com", {})]
    assert all("password" not in changes for _sub, changes in bankid.provider_calls("update_user"))

  async def test_answers_409_when_the_personnummer_has_an_account(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    response = await signup(bankid, {"email": "x@example.com"})
    assert (response.status_code, body_of(response)["error"]) == (409, "already_linked")
    assert bankid.provider_calls("create_user") == []
    assert clears_flow(response)

  async def test_the_brand_gate_refuses_an_uninvited_address_and_keeps_the_flow(self, bankid: BankIdHarness) -> None:
    asked: list[dict[str, Any]] = []

    async def gate(_session: Any, **kwargs: Any) -> Any:
      asked.append(kwargs)
      return bankid_gate

    bankid.monkeypatch.setattr(bankid_routes, "evaluate_brand_signup_gate", gate)
    for lookup_failed, status, code in ((False, 403, "signup_not_allowed"), (True, 503, "brand_lookup_failed")):
      bankid_gate = type("Gate", (), {"allowed": False, "lookup_failed": lookup_failed})()
      response = await signup(bankid, **{"x-forwarded-host": "app.byra.example"})
      assert (response.status_code, body_of(response)["error"]) == (status, code)
      assert not clears_flow(response)
    assert asked[0]["host"] == "app.byra.example"
    assert asked[0]["email"] == "fresh@example.com"
    assert bankid.provider_calls("create_user") == []


@pytest.mark.asyncio
class TestSignupRollback:
  async def assert_rolled_back(self, bankid: BankIdHarness, response: Response, status: int = 500) -> None:
    assert response.status_code == status
    assert len(bankid.provider_calls("delete_user")) == 1
    assert bankid.idp.users == {}
    assert await bankid.identities() == await bankid.user_ids() == []
    assert bankid.accept.calls == bankid.exchange.minted == []

  async def test_when_the_identity_insert_fails(self, bankid: BankIdHarness) -> None:
    await bankid.refuse("INSERT", "bankid_identities")
    response = await signup(bankid)
    await self.assert_rolled_back(bankid, response)
    assert body_of(response)["error"] == "internal_error"

  async def test_when_the_confirmation_mail_cannot_be_sent(self, bankid: BankIdHarness) -> None:
    bankid.mail.answer = BankIdConfirmationMail(ok=False, step="send", message="Email service not configured")
    response = await signup(bankid)
    await self.assert_rolled_back(bankid, response)
    assert body_of(response) == {"error": "internal_error", "message": "Kunde inte skicka bekräftelsemailet. Försök igen."}

  async def test_when_the_mailer_raises(self, bankid: BankIdHarness) -> None:
    bankid.mail.answer = PortStub("the mail")
    await self.assert_rolled_back(bankid, await signup(bankid))

  async def test_when_the_app_metadata_update_fails(self, bankid: BankIdHarness) -> None:
    bankid.idp.fail["update_user"] = IdentityError("meta boom", status=500)
    await self.assert_rolled_back(bankid, await signup(bankid))
    assert bankid.mail.calls == []

  async def test_when_the_account_row_cannot_be_written(self, bankid: BankIdHarness) -> None:
    await bankid.refuse("INSERT", "profiles")
    await self.assert_rolled_back(bankid, await signup(bankid))

  async def test_when_another_tab_spent_the_session_first(self, bankid: BankIdHarness) -> None:
    await bankid.spend()
    await self.assert_rolled_back(bankid, await signup(bankid), 400)
    assert bankid.mail.calls == []

  async def test_not_on_the_happy_path(self, bankid: BankIdHarness) -> None:
    assert (await signup(bankid)).status_code == 200
    assert bankid.provider_calls("delete_user") == []


@pytest.mark.asyncio
class TestSignupAcceptance:
  async def test_is_recorded_once_the_account_can_no_longer_roll_back(self, bankid: BankIdHarness) -> None:
    mailed_first: list[bool] = []

    async def accept(_session: Any, user_id: Any) -> bool:
      mailed_first.append(len(bankid.mail.calls) == 1)
      accepted.append(user_id)
      return True

    accepted: list[Any] = []
    bankid.monkeypatch.setattr(bankid_routes, "record_signup_acceptances", accept)
    assert (await signup(bankid)).status_code == 200
    assert mailed_first == [True]
    assert accepted == [(await bankid.identities())[0]["user_id"]]

  @pytest.mark.parametrize("answer", [False, PortStub("acceptance")])
  async def test_does_not_fail_the_signup(self, bankid: BankIdHarness, answer: Any) -> None:
    bankid.accept.answer = answer
    response = await signup(bankid)
    assert (response.status_code, body_of(response)["data"]["status"]) == (200, "confirmation_sent")
    assert bankid.provider_calls("delete_user") == []


@pytest.mark.asyncio
class TestLogin:
  async def test_answers_404_when_the_personnummer_has_no_account(self, bankid: BankIdHarness) -> None:
    """The TS's PGRST116 case (no row) is the same read here."""
    response = await login(bankid)
    assert response.status_code == 404
    assert body_of(response) == {"error": "no_account", "givenName": "Anna", "surname": "Andersson"}
    assert bankid.exchange.minted == []
    assert clears_flow(response)

  async def test_answers_503_when_the_identity_lookup_fails(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    await bankid.session.execute(text("ALTER TABLE bankid_identities RENAME COLUMN email_verified_at TO gone"))
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (503, "service_unavailable")
    assert bankid.exchange.minted == []
    assert not clears_flow(response)

  async def test_signs_a_verified_identity_in(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    response = await login(bankid)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert data.pop("tokenHash").startswith(FAKE_TOKEN)
    assert data == {"type": "magiclink", "isNewUser": False}
    assert bankid.exchange.minted == [user.auth0_sub]
    assert bankid.mail.calls == []
    assert await bankid.spent() == ["test-session"]

  async def test_answers_500_when_no_session_can_be_made(self, bankid: BankIdHarness) -> None:
    await bankid.account()

    def none_configured() -> None:
      raise RuntimeError("no secret")

    bankid.monkeypatch.setattr(bankid_routes, "bankid_session_exchange", none_configured)
    response = await login(bankid)
    assert (response.status_code, body_of(response)) == (500, {"error": "Failed to create session"})
    assert clears_flow(response)

  async def test_an_identity_without_an_address_never_completes(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    bankid.provider_user(user).email = None
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (500, "session_invalid")
    assert clears_flow(response)


class TestSessionExchange:
  @pytest.mark.asyncio
  async def test_the_assertion_names_the_account_for_a_minute(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    bankid.monkeypatch.setattr(settings, "BANKID_LOGIN_ASSERTION_SECRET", "s" * 32)
    bankid.monkeypatch.setattr(settings, "AUTH0_DOMAIN", "tenant.example.test")
    exchange = bankid_session_exchange()
    assert isinstance(exchange, SignedAssertionExchange)
    tokens = [await exchange.mint(bankid.provider_user(user)) for _ in range(2)]
    claims = [jwt.decode(t, "s" * 32, algorithms=["HS256"], audience="https://tenant.example.test/", issuer=settings.API_BASE_URL) for t in tokens]
    assert (claims[0]["sub"], claims[0]["email"], claims[0]["amr"]) == (user.auth0_sub, "existing@example.com", ["bankid"])
    assert claims[0]["exp"] - claims[0]["iat"] == session_exchange.ASSERTION_LIFETIME_SECONDS == 60
    assert claims[0]["jti"] != claims[1]["jti"]

  def test_there_is_none_outside_development_without_a_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BANKID_LOGIN_ASSERTION_SECRET", "")
    monkeypatch.setattr(type(settings), "is_development", lambda _self: False)
    monkeypatch.setattr(type(settings), "is_testing", lambda _self: False)
    with pytest.raises(RuntimeError, match="FORTKNOX_BANKID_LOGIN_ASSERTION_SECRET"):
      bankid_session_exchange()


@pytest.mark.asyncio
class TestPendingIdentities:
  """The address was never proven (security audit 2026-09)."""

  async def test_login_is_refused_and_the_confirmation_mail_sent_again(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell()
    response = await login(bankid, **{"x-forwarded-host": "app.example.test"})
    assert (response.status_code, body_of(response)["error"]) == (403, "email_unconfirmed")
    assert body_of(response)["message"].startswith("Bekräfta din e-postadress först")
    assert "tokenHash" not in body_of(response)
    assert bankid.exchange.minted == []
    assert bankid.mail.calls == [((), {"sub": user.auth0_sub, "email": "typed@example.com", "host": "app.example.test"})]
    assert bankid.provider_calls("update_user") == await bankid.spent() == []
    assert clears_flow(response)

  async def test_login_is_refused_as_well_when_the_mail_cannot_be_sent(self, bankid: BankIdHarness) -> None:
    await bankid.pending_shell()
    bankid.mail.answer = BankIdConfirmationMail(ok=False, step="generate_link")
    assert (await login(bankid)).status_code == 403

  async def test_login_goes_on_once_the_address_is_verified_at_the_provider(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell(email_verified=True)
    response = await login(bankid)
    assert response.status_code == 200
    assert bankid.exchange.minted == [user.auth0_sub]
    assert (await bankid.identities())[0]["email_verified_at"] is not None
    assert bankid.provider_user(user).app_metadata["bankid_linked"] is True
    assert bankid.mail.calls == []

  async def test_login_heals_a_missing_flag_before_it_mails_again(self, bankid: BankIdHarness) -> None:
    """A row of the old flow: the provider vouches for an address nobody proved for this BankID, so it is proven anew."""
    user = await bankid.pending_shell(email_verified=True, app_metadata={"bankid_linked": True, "has_password": False})
    assert (await login(bankid)).status_code == 403
    healed = {"bankid_linked": True, "has_password": False, "bankid_pending": True}
    assert bankid.provider_calls("update_user") == [(user.auth0_sub, {"app_metadata": healed, "email_verified": False})]
    assert len(bankid.mail.calls) == 1
    assert (await bankid.identities())[0]["email_verified_at"] is None

  @pytest.mark.parametrize("adopted", [{"google": True}, {"app_metadata": {"bankid_pending": True, "has_password": True}}])
  async def test_login_revokes_the_link_once_the_address_owner_adopted_the_account(self, bankid: BankIdHarness, adopted: dict[str, Any]) -> None:
    user = await bankid.pending_shell("victim@example.com", **adopted)
    has_password = "app_metadata" in adopted
    response = await login(bankid)
    assert response.status_code == 404
    assert (body_of(response)["error"], body_of(response)["givenName"]) == ("no_account", "Anna")
    assert bankid.exchange.minted == bankid.mail.calls == await bankid.identities() == []
    assert bankid.provider_calls("update_user") == [(user.auth0_sub, {"app_metadata": {"bankid_pending": None, "has_password": has_password}})]
    assert bankid.provider_calls("delete_user") == []

  @pytest.mark.parametrize("attempt", [login, signup])
  async def test_keeps_the_link_and_the_flow_when_the_provider_cannot_be_read(
    self, bankid: BankIdHarness, attempt: Callable[[BankIdHarness], Awaitable[Response]]
  ) -> None:
    user = await bankid.pending_shell()
    bankid.idp.fail["get_user"] = IdentityError("boom", status=500)
    response = await attempt(bankid)
    assert (response.status_code, body_of(response)["error"]) == (500, "internal_error")
    assert not clears_flow(response)
    assert [identity["user_id"] for identity in await bankid.identities()] == [user.id]
    assert await bankid.spent() == []

  async def test_sends_no_mail_that_could_not_promote_when_the_flag_cannot_be_healed(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell(app_metadata={"has_password": False})
    bankid.idp.fail["update_user"] = IdentityError("boom", status=500)
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (500, "internal_error")
    assert not clears_flow(response)
    assert bankid.mail.calls == []
    assert [identity["user_id"] for identity in await bankid.identities()] == [user.id]

  async def test_signup_replaces_a_stale_unadopted_account(self, bankid: BankIdHarness) -> None:
    stale = await bankid.pending_shell("typo@exmaple.com")
    response = await signup(bankid, {"email": "correct@example.com"})
    assert (response.status_code, body_of(response)["data"]["status"]) == (200, "confirmation_sent")
    assert bankid.provider_calls("delete_user") == [(stale.auth0_sub, {})]
    assert stale.id not in await bankid.user_ids()
    assert bankid.provider_calls("create_user") == [("correct@example.com", {})]
    assert bankid.mail.calls[0][1]["email"] == "correct@example.com"
    assert len(await bankid.identities()) == 1

  async def test_signup_never_deletes_an_adopted_account(self, bankid: BankIdHarness) -> None:
    victim = await bankid.pending_shell("victim@example.com", email_verified=True, google=True)
    assert (await signup(bankid, {"email": "mine@example.com"})).status_code == 200
    assert bankid.provider_calls("delete_user") == []
    assert bankid.provider_calls("update_user")[0] == (victim.auth0_sub, {"app_metadata": {"bankid_pending": None, "has_password": False}})
    assert victim.id in await bankid.user_ids()
    (identity,) = await bankid.identities()
    assert identity["user_id"] != victim.id
    assert bankid.provider_calls("create_user") == [("mine@example.com", {})]

  async def test_signup_fails_closed_when_the_stale_account_cannot_be_deleted(self, bankid: BankIdHarness) -> None:
    stale = await bankid.pending_shell()
    bankid.idp.fail["delete_user"] = IdentityError("boom", status=500)
    response = await signup(bankid, {"email": "correct@example.com"})
    assert response.status_code == 500
    assert bankid.provider_calls("create_user") == []
    assert not clears_flow(response)
    assert (await bankid.identities())[0]["user_id"] == stale.id


def company_role(company_id: int, registration_number: str, legal_entity_type: str, legal_name: str) -> dict[str, Any]:
  return {
    "companyId": company_id,
    "companyRegistrationNumber": registration_number,
    "legalName": legal_name,
    "legalEntityType": legal_entity_type,
    "positionTypes": ["LE"],
    "positionDescriptions": ["Styrelseledamot"],
    "positionStart": "2020-01-01",
    "positionEnd": None,
    "companyStatus": "Active",
  }


@pytest.mark.asyncio
class TestEnrichment:
  async def _stored(self, bankid: BankIdHarness) -> list[dict[str, Any]]:
    return [dict(row) for row in (await bankid.session.execute(text("SELECT * FROM bankid_enrichment"))).mappings()]

  def _tic_has(self, bankid: BankIdHarness, roles: list[dict[str, Any]]) -> None:
    bankid.enrich.answer = {"status": "Completed", "secureUrl": "/api/v1/enrichment/data/abc", "requestedTypes": [], "completedTypes": []}
    bankid.enrichment_data.answer = {
      "personalNumber": ANNA["personalNumber"],
      "name": ANNA["name"],
      "enrichedAtUtc": "2026-01-01T00:00:00Z",
      "spar": {"Folkbokforingsadress_SvenskAdress_Utdelningsadress1": "Testgatan 1"},
      "companyRoles": roles,
    }

  async def test_requests_both_types_and_stores_only_the_company_roles(self, bankid: BankIdHarness) -> None:
    roles = [company_role(1, "5566778899", "Aktiebolag", "Test AB")]
    self._tic_has(bankid, roles)
    assert (await signup(bankid)).status_code == 200
    assert bankid.enrich.last == ("test-session", ["SPAR", "CompanyRoles"])
    assert bankid.enrichment_data.last == ("/api/v1/enrichment/data/abc",)
    (row,) = await self._stored(bankid)
    assert (row["company_roles"], row["enriched_at_utc"]) == (roles, datetime(2026, 1, 1, tzinfo=UTC))
    assert row["user_id"] == (await bankid.identities())[0]["user_id"]
    assert "Testgatan" not in repr(row)
    assert ANNA["personalNumber"] not in repr(row)

  async def test_stores_a_sole_trader_firm_only_when_it_is_the_persons_own(self, bankid: BankIdHarness) -> None:
    self._tic_has(
      bankid,
      [
        company_role(1, "1982010112390001", "Enskild näringsidkare", "Anna Andersson"),
        company_role(2, "1990010112340001", "Enskild näringsidkare", "Anna Andersson"),
        company_role(3, "2002010112360001", "Enskild näringsidkare", "Anna Andersson"),
        company_role(4, "5560360793", "Aktiebolag", "Exempel AB"),
      ],
    )
    assert (await signup(bankid)).status_code == 200
    assert [role["companyId"] for role in (await self._stored(bankid))[0]["company_roles"]] == [2, 4]

  async def test_a_login_replaces_the_stored_roles(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    self._tic_has(bankid, [company_role(1, "5566778899", "Aktiebolag", "Test AB")])
    await login(bankid)
    bankid.enrichment_data.answer["companyRoles"] = []
    await bankid.call("/bankid/complete", headers=flow_headers("login", session_id="next-session"))
    assert [row["company_roles"] for row in await self._stored(bankid)] == [[]]

  async def test_never_fails_the_login(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    bankid.enrich.answer = TICAPIError("Request timeout", None, "TIMEOUT")
    assert (await login(bankid)).status_code == 200
    assert await self._stored(bankid) == []


@pytest.mark.asyncio
class TestTheSealedIdentification:
  """TIC hands a completed result out at most twice (#2471)."""

  async def test_login_completes_from_the_cookie(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    bankid.collect.answer = COLLECT_REFUSED
    response = await login(bankid, **flow_headers("login", result=seal_bankid_result(ANNA)))
    assert response.status_code == 200
    assert bankid.collect.calls == []
    assert bankid.exchange.minted == [user.auth0_sub]

  async def test_signup_creates_the_account_from_the_cookie(self, bankid: BankIdHarness) -> None:
    bankid.collect.answer = COLLECT_REFUSED
    response = await signup(bankid, {"email": "anna@example.com"}, **flow_headers("signup", result=seal_bankid_result(ANNA)))
    assert response.status_code == 200
    assert bankid.collect.calls == []
    assert bankid.idp.users[created_sub(bankid, "anna@example.com")].user_metadata == {"full_name": "Anna Andersson"}
    assert decrypt_personal_number((await bankid.identities())[0]["personal_number_enc"]) == ANNA["personalNumber"]
    assert len(bankid.mail.calls) == 1

  async def test_asks_tic_once_when_nothing_is_sealed(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    assert (await login(bankid)).status_code == 200
    assert bankid.collect.calls == [(("test-session",), {})]

  @pytest.mark.parametrize("status", ["collected", "pending"])
  async def test_refuses_and_ends_the_flow_when_tic_has_no_identification(self, bankid: BankIdHarness, status: str) -> None:
    bankid.collect.answer = tic_session(status=status, user=None)
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (400, "session_invalid")
    assert clears_flow(response)


@pytest.mark.asyncio
class TestInputValidation:
  async def test_answers_400_when_the_session_is_not_complete(self, bankid: BankIdHarness) -> None:
    bankid.collect.answer = tic_session(status="pending", user=None)
    response = await signup(bankid)
    assert (response.status_code, body_of(response)["error"]) == (400, "session_invalid")

  async def test_trims_the_typed_email_as_js_does(self, bankid: BankIdHarness) -> None:
    response = await signup(bankid, {"email": "\ufeffFresh@Example.com\u00a0"})
    assert body_of(response) == {"data": {"status": "confirmation_sent", "email": "fresh@example.com"}}

  @pytest.mark.parametrize("body", [{}, {"email": "  "}, {"email": "\ufeff"}, None, {"email": 5}])
  async def test_answers_400_when_a_signup_names_no_email(self, bankid: BankIdHarness, body: Any) -> None:
    response = await signup(bankid, body)
    assert (response.status_code, body_of(response)) == (400, {"error": "email is required for signup"})
    assert bankid.collect.calls == []
    assert not clears_flow(response)


@pytest.mark.asyncio
class TestTheCookieAloneNamesASession:
  async def test_refuses_a_stale_tab(self, bankid: BankIdHarness) -> None:
    assert (await signup(bankid, **STALE_TAB)).status_code == 400
    assert bankid.collect.calls == []

  async def test_ignores_a_session_and_a_mode_in_the_body(self, bankid: BankIdHarness) -> None:
    response = await bankid.call("/bankid/complete", {"sessionId": "attacker-session", "mode": "login"})
    assert (response.status_code, body_of(response)["error"]) == (400, "session_invalid")
    assert bankid.collect.calls == []

  async def test_refuses_a_session_opened_as_a_link_flow(self, bankid: BankIdHarness) -> None:
    response = await bankid.call("/bankid/complete", {"email": "attacker@example.com"}, headers=flow_headers("link"))
    assert (response.status_code, body_of(response)["error"]) == (400, "session_invalid")
    assert bankid.collect.calls == []

  async def test_spends_the_flow_on_success(self, bankid: BankIdHarness) -> None:
    response = await signup(bankid)
    assert response.status_code == 200
    assert len(bankid.mail.calls) == 1
    assert clears_flow(response)
    assert await bankid.spent() == ["test-session"]

  async def test_refuses_a_login_whose_session_another_tab_spent(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    assert (await login(bankid)).status_code == 200
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (400, "session_invalid")
    assert len(bankid.exchange.minted) == 1

  async def test_fails_closed_when_the_claim_errors_for_any_other_reason(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    await bankid.refuse("INSERT", "bankid_consumed_sessions")
    assert (await login(bankid)).status_code == 400
    assert bankid.exchange.minted == []

  async def test_the_claim_is_committed_before_a_session_is_made(self, bankid: BankIdHarness) -> None:
    await bankid.account()
    steps: list[str] = []
    commit, mint = bankid.session.commit, bankid.exchange.mint

    async def recorded_commit() -> None:
      steps.append("commit")
      await commit()

    async def recorded_mint(user: Any) -> str:
      steps.append("mint")
      return await mint(user)

    bankid.monkeypatch.setattr(bankid.session, "commit", recorded_commit)
    bankid.monkeypatch.setattr(bankid.exchange, "mint", recorded_mint)
    await login(bankid)
    assert steps == ["commit", "mint"]


@pytest.mark.asyncio
class TestCompleteFailures:
  @pytest.mark.parametrize(
    ("error", "status", "code"),
    [
      (TICAPIError("Request timeout", None, "TIMEOUT"), 503, "service_unavailable"),
      (TICAPIError("bad gateway", 500), 502, "service_unavailable"),
      (RuntimeError("boom"), 500, "internal_error"),
    ],
  )
  async def test_keep_the_flow(self, bankid: BankIdHarness, error: Exception, status: int, code: str) -> None:
    bankid.collect.answer = error
    response = await login(bankid)
    assert (response.status_code, body_of(response)["error"]) == (status, code)
    assert not clears_flow(response)


STARTED = {"sessionId": "secret-session", "autoStartToken": "ast", "qrStartToken": "qst", "qrStartSecret": "qss", "orderRef": "order-ref"}


@pytest.mark.asyncio
class TestStart:
  @pytest.mark.parametrize("body", [{"mode": "admin"}, {}, None, {"mode": ["login"]}])
  async def test_rejects_a_request_that_names_no_flow(self, bankid: BankIdHarness, body: Any) -> None:
    response = await bankid.call("/bankid/start", body)
    assert (response.status_code, body_of(response)) == (400, {"error": "mode is required"})
    assert bankid.start.calls == []

  async def test_withholds_the_session_id_and_puts_it_in_the_cookie(self, bankid: BankIdHarness) -> None:
    bankid.start.answer = STARTED
    response = await bankid.call("/bankid/start", {"mode": "signup"}, headers={"x-real-ip": "203.0.113.7", "user-agent": "TestAgent"})
    data = body_of(response)["data"]
    assert data == {"flowId": data["flowId"], "autoStartToken": "ast", "qrStartToken": "qst", "qrStartSecret": "qss"}
    cookie = reissued_cookie(response) or ""
    assert all(attribute in cookie for attribute in ("HttpOnly", "Secure", "Path=/", "SameSite=lax"))
    flow = reissued_flow(response)
    assert flow is not None
    assert (flow.session_id, flow.mode, flow.flow_id, flow.user_id, flow.result) == ("secret-session", "signup", data["flowId"], None, None)
    assert bankid.start.last[1] == "TestAgent"

  async def test_starts_one_session_per_address_and_cooldown(self, bankid: BankIdHarness) -> None:
    bankid.start.answer = STARTED
    assert (await bankid.call("/bankid/start", {"mode": "login"})).status_code == 200
    # A malformed request does not spend the cooldown, and is not refused by it.
    assert (await bankid.call("/bankid/start", {"mode": "admin"})).status_code == 400
    response = await bankid.call("/bankid/start", {"mode": "login"})
    assert (response.status_code, body_of(response)) == (429, {"error": "Too many requests"})
    bankid.monkeypatch.setattr(bankid_routes, "BANKID_START_COOLDOWN_SECONDS", 0.0)
    assert (await bankid.call("/bankid/start", {"mode": "login"})).status_code == 200

  async def test_the_cooldown_map_forgets_old_addresses(self, bankid: BankIdHarness) -> None:
    bankid.monkeypatch.setattr(bankid_routes, "_START_COOLDOWNS_MAX", 2)
    cooldowns = {f"192.0.2.{n}": -1000.0 for n in range(3)}
    bankid.monkeypatch.setattr(bankid_routes, "_start_cooldowns", cooldowns)
    bankid.start.answer = STARTED
    await bankid.call("/bankid/start", {"mode": "login"})
    assert len(cooldowns) == 1

  @pytest.mark.parametrize(
    ("error", "status", "code"),
    [
      (TICAPIError("no key", None, "NOT_CONFIGURED"), 503, "not_configured"),
      (TICAPIError("slow down", 429, "RATE_LIMIT_EXCEEDED"), 429, "rate_limit"),
      (TICAPIError("Request timeout", None, "TIMEOUT"), 503, "service_unavailable"),
      (TICAPIError("bad gateway", 500), 502, "service_unavailable"),
      (RuntimeError("boom"), 500, "internal_error"),
    ],
  )
  async def test_maps_tics_failures(self, bankid: BankIdHarness, error: Exception, status: int, code: str) -> None:
    bankid.start.answer = error
    response = await bankid.call("/bankid/start", {"mode": "login"})
    assert (response.status_code, body_of(response)["error"]) == (status, code)
    assert reissued_cookie(response) is None

  @pytest.mark.usefixtures("tic_registered")
  async def test_is_public_through_the_dispatcher(self, bankid: BankIdHarness, client: AsyncClient) -> None:
    bankid.start.answer = STARTED
    response = await client.post("/extensions/ext/tic/bankid/start", json={"mode": "login"})
    assert response.status_code == 200
    assert "secret-session" not in response.text
    assert "__Host-accounted-bankid-flow=" in response.headers["set-cookie"]


async def poll(bankid: BankIdHarness, body: Any, headers: dict[str, str] | None = None) -> Response:
  return await bankid.call("/bankid/poll", body, headers=headers)


@pytest.mark.asyncio
class TestPoll:
  async def test_answers_404_when_the_browser_holds_no_flow(self, bankid: BankIdHarness) -> None:
    for body in ({"sessionId": "attacker-session"}, {"mode": "login"}):
      response = await poll(bankid, body)
      assert (response.status_code, body_of(response)) == (404, {"error": "no_session"})
    assert bankid.poll.calls == []

  async def test_never_returns_the_personnummer(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = tic_session(hintCode=None)
    response = await poll(bankid, {"mode": "signup"}, flow_headers("signup"))
    assert ANNA["personalNumber"] not in bytes(response.body).decode()
    assert body_of(response) == {"data": {"status": "complete", "user": {"givenName": "Anna", "surname": "Andersson"}}}

  async def test_withholds_the_holders_name_from_a_probe(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = tic_session()
    assert body_of(await poll(bankid, {"mode": "signup", "probe": True}, flow_headers("signup"))) == {"data": {"flowId": TEST_FLOW_ID, "status": "complete"}}
    assert body_of(await poll(bankid, {"mode": "signup"}, flow_headers("signup")))["data"]["user"] == {"givenName": "Anna", "surname": "Andersson"}

  @pytest.mark.parametrize("held", [None, "login"])
  async def test_a_probe_with_no_flow_of_its_own_finds_nothing_to_resume(self, bankid: BankIdHarness, held: Any) -> None:
    response = await poll(bankid, {"mode": "signup", "probe": True}, flow_headers(held) if held else None)
    assert (response.status_code, body_of(response)) == (200, {"data": None})
    assert bankid.poll.calls == []

  async def test_refuses_another_modes_flow(self, bankid: BankIdHarness) -> None:
    response = await poll(bankid, {"mode": "signup"}, flow_headers("login"))
    assert (response.status_code, body_of(response)) == (404, {"error": "no_session"})
    assert bankid.poll.calls == []
    assert not clears_flow(response)

  async def test_polls_when_the_mode_and_the_tabs_flow_id_match(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = {"status": "pending", "hintCode": "userSign", "message": "Skriv in din kod", "qrStartToken": "t", "qrStartSecret": "s"}
    response = await poll(bankid, {"mode": "signup"}, flow_headers("signup"))
    assert (response.status_code, body_of(response)) == (200, {"data": bankid.poll.answer})
    assert bankid.poll.calls == [(("test-session",), {})]
    assert reissued_cookie(response) is None

  async def test_refuses_a_stale_tab(self, bankid: BankIdHarness) -> None:
    response = await poll(bankid, {"mode": "signup"}, {**flow_headers("signup"), **STALE_TAB})
    assert (response.status_code, body_of(response)) == (404, {"error": "no_session"})
    assert bankid.poll.calls == []

  @pytest.mark.parametrize(
    "answer",
    [
      TICAPIError("gone", 404),
      TICAPIError("gone", 410),
      TICAPIError("TIC Identity API error: invalidParameters:No such order", 400),
      {"error": "session expired"},
      None,
    ],
  )
  async def test_answers_no_session_for_an_order_tic_forgot_and_keeps_the_cookie(self, bankid: BankIdHarness, answer: Any) -> None:
    bankid.poll.answer = answer
    response = await poll(bankid, {"mode": "login"}, flow_headers("login"))
    assert (response.status_code, body_of(response)) == (404, {"error": "no_session"})
    assert not clears_flow(response)

  @pytest.mark.parametrize(
    ("error", "status", "code"),
    [
      (TICAPIError("TIC Identity API error: bad gateway", 500), 502, "service_unavailable"),
      (TICAPIError("TIC Identity API error: No such order", 500), 502, "service_unavailable"),
      (TICAPIError("slow down", 429, "RATE_LIMIT_EXCEEDED"), 429, "rate_limit"),
      (TICAPIError("Request timeout", None, "TIMEOUT"), 503, "service_unavailable"),
      (RuntimeError("boom"), 500, "internal_error"),
    ],
  )
  async def test_maps_tics_failures(self, bankid: BankIdHarness, error: Exception, status: int, code: str) -> None:
    bankid.poll.answer = error
    response = await poll(bankid, {"mode": "login"}, flow_headers("login"))
    assert (response.status_code, body_of(response)["error"]) == (status, code)

  async def test_extends_the_window_once_the_identification_completes(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = tic_session()
    cookie = reissued_cookie(await poll(bankid, {"mode": "signup"}, flow_headers("signup"))) or ""
    assert "Max-Age=900" in cookie


@pytest.mark.asyncio
class TestPollSealsTheIdentification:
  """#2471."""

  async def test_the_first_time_tic_reports_completion(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = tic_session()
    response = await poll(bankid, {"mode": "login"}, flow_headers("login"))
    flow = reissued_flow(response)
    assert flow is not None
    assert open_bankid_result(flow) == ANNA
    assert (flow.session_id, flow.flow_id, flow.mode) == ("test-session", TEST_FLOW_ID, "login")

  async def test_and_answers_from_the_cookie_after_that(self, bankid: BankIdHarness) -> None:
    sealed = seal_bankid_result(ANNA)
    headers = flow_headers("signup", result=sealed)
    response = await poll(bankid, {"mode": "signup"}, headers)
    assert body_of(response) == {"data": {"status": "complete", "user": {"givenName": "Anna", "surname": "Andersson"}}}
    probe = await poll(bankid, {"mode": "signup", "probe": True}, headers)
    assert body_of(probe) == {"data": {"flowId": TEST_FLOW_ID, "status": "complete"}}
    assert bankid.poll.calls == []
    for answered in (response, probe):
      flow = reissued_flow(answered)
      assert flow is not None
      assert flow.result == sealed
      assert flow.expires_at > now_ms() + 800_000

  async def test_answers_complete_unsealed_without_an_encryption_key(self, bankid: BankIdHarness) -> None:
    bankid.monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "")
    bankid.monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "test-timeout-secret")
    bankid.poll.answer = tic_session()
    response = await poll(bankid, {"mode": "login"}, flow_headers("login"))
    assert (response.status_code, body_of(response)["data"]["status"]) == (200, "complete")
    flow = reissued_flow(response)
    assert flow is not None
    assert flow.result is None

  async def test_turns_collected_into_failed_when_nothing_is_sealed(self, bankid: BankIdHarness) -> None:
    bankid.poll.answer = {"status": "collected", "user": ANNA}
    response = await poll(bankid, {"mode": "login"}, flow_headers("login"))
    assert body_of(response) == {"data": {"status": "failed", "message": "BankID-identifieringen gick inte att hämta. Försök igen."}}
    assert response.headers.getlist("set-cookie") == []


@pytest.mark.asyncio
class TestCancel:
  async def test_cancels_the_flow_this_browser_holds(self, bankid: BankIdHarness) -> None:
    response = await bankid.call("/bankid/cancel", {"sessionId": "someone-elses-session"}, headers=flow_headers("signup"))
    assert (response.status_code, body_of(response)) == (200, {"data": {"cancelled": True}})
    assert clears_flow(response)
    assert bankid.cancel.calls == [(("test-session",), {})]

  async def test_clears_the_cookie_when_tic_cannot_be_reached(self, bankid: BankIdHarness) -> None:
    bankid.cancel.answer = RuntimeError("network down")
    response = await bankid.call("/bankid/cancel", headers=flow_headers("signup"))
    assert response.status_code == 200
    assert clears_flow(response)

  async def test_leaves_a_newer_flow_to_the_tab_that_opened_it(self, bankid: BankIdHarness) -> None:
    response = await bankid.call("/bankid/cancel", headers={**flow_headers("signup"), **STALE_TAB})
    assert (response.status_code, body_of(response)) == (200, {"data": {"cancelled": False, "replaced": True}})
    assert not clears_flow(response)
    assert bankid.cancel.calls == []

  async def test_succeeds_when_there_is_no_flow(self, bankid: BankIdHarness) -> None:
    assert (await bankid.call("/bankid/cancel")).status_code == 200
    assert bankid.cancel.calls == []


@pytest.mark.asyncio
class TestLogs:
  async def test_carry_neither_the_personnummer_nor_a_whole_session_id(self, bankid: BankIdHarness) -> None:
    bankid.monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    session_id = "0123456789abcdef-session"
    bankid.poll.answer = tic_session()
    with capture_logs() as logged:
      await poll(bankid, {"mode": "signup"}, flow_headers("signup", session_id=session_id))
      bankid.idp.fail["create_user"] = IdentityError("taken", code="email_exists")
      await bankid.call("/bankid/complete", FRESH, headers=flow_headers("signup", session_id=session_id))
      bankid.collect.answer = tic_session(status="collected", user=None)
      await bankid.call("/bankid/complete", headers=flow_headers("login", session_id=session_id))
      await bankid.call("/bankid/complete", headers={**flow_headers("login", session_id=session_id), **STALE_TAB})
    output = repr(logged)
    assert session_id[:8] in output
    for secret in (session_id, ANNA["personalNumber"], ANNA["givenName"], FRESH["email"]):
      assert secret not in output
