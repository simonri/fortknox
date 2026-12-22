"""Port of src/extensions/general/enable-banking/__tests__/session-expired.test.ts (22 cases, 26 rows): the dead-session
signature, POST /sync flipping a dead consent to 'expired', POST /connect renewing in place (and the psu_type and
initiating origin it records), and the auth-method pinning for Handelsbanken's Mobile BankID.

The client cases run over the api-client suite's replaced fetch (Transport). The /sync case uses the accounts-route
Harness (syncAccountTransactions replaced, as the TS mocked lib/sync) and reads the 'expired' flip off the row
persist_bank_sync_failure writes. The /connect cases use the connect-route Harness (startAuthorization and the
auth-method lookup replaced, as the TS stubbed fetch for /auth); the TS's update/insert spies are the rows the request
leaves behind, and "staged before startAuthorization" is read inside the replaced startAuthorization. The brand
registry the TS mocked (books.partner.example the one registered host) is replaced the same way, with a local
canonical origin.
"""

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.companies import trusted_origin
from api.companies.branding import BrandLookup
from api.models.user import User
from api.open_banking.api_client import (
  REAUTH_REQUIRED_MESSAGE,
  SessionExpiredError,
  get_all_transactions_with_raw,
  get_preferred_auth_method_details,
  is_session_expired_response,
  start_authorization,
)
from api.open_banking.connect_proxy import hosted_eb_callback
from api.settings import settings
from api.tests.banking import test_enable_banking_connect_route as connect_suite
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness as SyncHarness
from api.tests.banking.test_enable_banking_api_client import Transport, ok_json, resp
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SYNC = route("POST", "/sync")
CONNECT = route("POST", "/connect")

CLOSED_SESSION_BODY = '{"code": 401, "message": "Session is closed", "error": "CLOSED_SESSION", "detail": null}'


class TestIsSessionExpiredResponse:
  def test_matches_the_closed_session_401_from_the_screenshot(self) -> None:
    assert is_session_expired_response(401, CLOSED_SESSION_BODY) is True

  def test_matches_the_lowercase_session_expired_variant(self) -> None:
    assert is_session_expired_response(401, '{"error":"session_expired"}') is True

  @pytest.mark.parametrize(
    "body",
    [
      '{"error":"EXPIRED_SESSION"}',
      '{"error":"INVALID_SESSION"}',
      '{"error":"SESSION_NOT_FOUND"}',
      '{"error":"WRONG_SESSION_STATUS"}',
      '{"message":"Session is closed"}',
    ],
  )
  def test_matches_session_dead_body(self, body: str) -> None:
    assert is_session_expired_response(401, body) is True
    # 403 is also a valid session-rejection status from some ASPSPs.
    assert is_session_expired_response(403, body) is True

  def test_does_not_match_a_bare_401_unauthorized(self) -> None:
    # An app-credential problem, not a dead session.
    assert is_session_expired_response(401, '{"error":"Unauthorized"}') is False

  def test_does_not_match_a_non_401_403_status_even_with_a_session_code_in_the_body(self) -> None:
    assert is_session_expired_response(500, CLOSED_SESSION_BODY) is False
    assert is_session_expired_response(400, '{"error":"ASPSP_ERROR"}') is False
    # The 400 Enable Banking answers a DELETE of a closed session: "already gone" for delete_session only, never a reason
    # for a sync to flip a row.
    assert is_session_expired_response(400, '{"code":400,"message":"Session is closed","error":"CLOSED_SESSION","detail":null}') is False


@pytest.fixture
def t(monkeypatch: pytest.MonkeyPatch) -> Transport:
  return Transport(monkeypatch)


@pytest.mark.asyncio
class TestGetAllTransactionsWithRawDeadSession:
  async def test_throws_session_expired_error_on_a_closed_session_401(self, t: Transport) -> None:
    t.impl = lambda: resp(401, CLOSED_SESSION_BODY)
    with pytest.raises(SessionExpiredError):
      await get_all_transactions_with_raw("acc-1", "2026-01-01", "2026-06-01")


@pytest.mark.asyncio
class TestSyncDeadSessionReconnect:
  async def test_flips_the_connection_to_expired_and_returns_a_reauth_required_409(
    self, monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h = SyncHarness(monkeypatch, session, company, user)
    h.sync_error = SessionExpiredError(401, CLOSED_SESSION_BODY)
    connection_id = await h.connection(status="active", bank_name="Nordea", accounts_data=[{"uid": "acc-1", "currency": "SEK", "enabled": True}])
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await SYNC(make_request("POST", "/sync", {"connection_id": connection_id}), ctx)
    assert res.status_code == 409
    body = body_of(res)
    assert body["reauth_required"] is True
    assert body["code"] == "SESSION_EXPIRED"
    assert body["connection_id"] == connection_id
    # Marked 'expired' so the UI offers the reconnect instead of looping on the dead session.
    row = (await session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": connection_id})).one()
    assert tuple(row) == ("expired", REAUTH_REQUIRED_MESSAGE)


class Brands:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def brand(host: str, *, session: Any = None) -> BrandLookup:
      return BrandLookup(brand=SimpleNamespace(domain=host) if host == "books.partner.example" else None, lookup_failed=False)

    monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", brand)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates) -> connect_suite.Harness:
  Brands(monkeypatch)
  return connect_suite.Harness(monkeypatch)


async def row(session: AsyncSession, connection_id: str) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM bank_connections WHERE id = :id"), {"id": connection_id})).mappings().one())


def connect_request(body: dict[str, Any], host: str = "localhost") -> Any:
  return make_request("POST", "/connect", body, host=host)


@pytest.mark.asyncio
class TestConnectReconnectInPlace:
  async def test_reuses_the_existing_row_and_keeps_it_out_of_the_stale_pending_sweep(
    self, h: connect_suite.Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User
  ) -> None:
    connection_id = await connect_suite.insert_connection(session, company, user, status="expired", provider="nordea-se", session_id=None)
    staged: list[dict[str, Any]] = []
    started = connect_suite.api_client.start_authorization

    async def start(*args: Any) -> Any:
      # The CSRF state is staged on the row before startAuthorization: before authorization_id exists.
      staged.append(await row(session, connection_id))
      return await started(*args)

    monkeypatch.setattr(connect_suite.api_client, "start_authorization", start)
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"connection_id": connection_id, "aspsp_name": "Nordea", "aspsp_country": "SE"}), ctx)
    assert res.status_code == 200
    body = body_of(res)
    assert body["connection_id"] == connection_id
    assert body["authorization_url"] == "https://bank.example/auth"
    # In place: a fresh authorization on the same row, never a new one.
    assert [str(r["id"]) for r in await connect_suite.connections(session, company)] == [connection_id]
    [first] = staged
    assert isinstance(first["oauth_state"], str) and first["oauth_state"]
    # The host the renewal was started from; a local canonical trusts other local hosts as they are.
    assert first["oauth_origin"] == "http://localhost"
    # 'expired', not 'pending': the cron's stale-pending cleanup cannot delete an established connection mid-reconnect.
    assert first["status"] == "expired"
    assert first["error_message"] is None
    assert first["authorization_id"] is None
    # The bank's authorization_id is recorded in a follow-up write (audit only).
    assert (await row(session, connection_id))["authorization_id"] == "auth-1"

  async def test_keeps_the_superseded_session_id_through_the_round_trip(
    self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The TS asserted the staging write never touched session_id: the callback needs the old id to move sibling
    # companies onto the renewed consent.
    connection_id = await connect_suite.insert_connection(session, company, user, status="expired", provider="nordea-se", session_id="sess-old")
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"connection_id": connection_id, "aspsp_name": "Nordea", "aspsp_country": "SE"}), ctx)
    assert res.status_code == 200
    assert (await row(session, connection_id))["session_id"] == "sess-old"


@pytest.mark.asyncio
class TestConnectPsuTypePersistence:
  async def test_reuses_the_stored_psu_type_on_reconnect_when_the_client_sends_no_override(
    self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # A 'personal' connection must not silently flip to 'business' on renewal (the Handelsbanken signing trap).
    connection_id = await connect_suite.insert_connection(
      session, company, user, status="expired", bank_name="Handelsbanken", provider="handelsbanken-se", session_id=None, psu_type="personal"
    )
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"connection_id": connection_id, "aspsp_name": "Handelsbanken", "aspsp_country": "SE"}), ctx)
    assert res.status_code == 200
    assert (await row(session, connection_id))["psu_type"] == "personal"

  async def test_lets_an_explicit_psu_type_override_the_stored_type(self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User) -> None:
    connection_id = await connect_suite.insert_connection(
      session, company, user, status="expired", bank_name="Handelsbanken", provider="handelsbanken-se", session_id=None, psu_type="business"
    )
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"connection_id": connection_id, "aspsp_name": "Handelsbanken", "aspsp_country": "SE", "psu_type": "personal"}), ctx)
    assert res.status_code == 200
    assert (await row(session, connection_id))["psu_type"] == "personal"

  async def test_persists_psu_type_on_a_fresh_connect_derived_from_entity_type(
    self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": company})
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"aspsp_name": "Handelsbanken", "aspsp_country": "SE"}), ctx)
    assert res.status_code == 200
    [inserted] = await connect_suite.connections(session, company)
    assert inserted["psu_type"] == "personal"

  async def test_records_the_initiating_brand_origin_on_a_fresh_connect_so_the_callback_can_return_there(
    self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"aspsp_name": "Handelsbanken", "aspsp_country": "SE"}, host="books.partner.example"), ctx)
    assert res.status_code == 200
    [inserted] = await connect_suite.connections(session, company)
    assert inserted["oauth_origin"] == "https://books.partner.example"
    # The provider-facing redirect URI is untouched: Enable Banking keeps sending the browser to the one registered
    # callback.
    [start_args] = h.start_calls
    assert start_args[2] == hosted_eb_callback()

  async def test_never_records_an_unregistered_request_host_it_collapses_to_the_canonical_origin(
    self, h: connect_suite.Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await CONNECT(connect_request({"aspsp_name": "Handelsbanken", "aspsp_country": "SE"}, host="evil.example"), ctx)
    assert res.status_code == 200
    [inserted] = await connect_suite.connections(session, company)
    assert inserted["oauth_origin"] == trusted_origin.get_canonical_app_origin()


async def preferred_name(aspsp_name: str, country: str, psu_type: Any) -> str | None:
  method = await get_preferred_auth_method_details(aspsp_name, country, psu_type)
  return method["name"] if method else None


@pytest.mark.asyncio
class TestAuthMethodSelection:
  """Handelsbanken Mobile BankID: a hidden DECOUPLED method is used only when requested explicitly."""

  def aspsps(self, t: Transport, aspsps: list[Any]) -> None:
    t.impl = lambda: ok_json({"aspsps": aspsps})

  async def test_pins_a_hidden_decoupled_method_with_no_psu_types(self, t: Transport) -> None:
    # Handelsbanken's real shape: BankID decoupled and hidden, Redirect the visible default. No psu_types = every type.
    self.aspsps(
      t,
      [
        {
          "name": "Handelsbanken",
          "country": "SE",
          "bic": "HANDSESS",
          "auth_methods": [
            {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "title": "Bank ID"},
            {"name": "REDIRECT", "approach": "REDIRECT", "hidden_method": False, "title": "Redirect"},
          ],
        }
      ],
    )
    assert await preferred_name("Handelsbanken", "SE", "business") == "BANKID"

  async def test_does_not_pin_a_visible_decoupled_method(self, t: Transport) -> None:
    # Lunar-class regression (PR #854): a visible decoupled method is already the bank's own default flow.
    lunar = {"name": "DECOUPLED", "approach": "DECOUPLED", "hidden_method": False, "title": "App"}
    self.aspsps(t, [{"name": "Lunar", "country": "SE", "auth_methods": [lunar]}])
    assert await preferred_name("Lunar", "SE", "business") is None

  async def test_does_not_pin_a_hidden_decoupled_method_scoped_to_a_different_psu_type(self, t: Transport) -> None:
    self.aspsps(
      t,
      [{"name": "Testbank", "country": "SE", "auth_methods": [{"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "psu_types": ["personal"]}]}],
    )
    assert await preferred_name("Testbank", "SE", "business") is None

  async def test_pins_a_hidden_decoupled_method_whose_psu_types_matches_or_is_empty(self, t: Transport) -> None:
    self.aspsps(
      t,
      [
        {
          "name": "Testbank",
          "country": "SE",
          "auth_methods": [{"name": "BANKID_BUSINESS", "approach": "DECOUPLED", "hidden_method": True, "psu_types": ["business"]}],
        }
      ],
    )
    assert await preferred_name("Testbank", "SE", "business") == "BANKID_BUSINESS"
    # An empty psu_types array is treated like a missing one: applies to all.
    self.aspsps(
      t, [{"name": "Testbank", "country": "SE", "auth_methods": [{"name": "BANKID_ALL", "approach": "DECOUPLED", "hidden_method": True, "psu_types": []}]}]
    )
    assert await preferred_name("Testbank", "SE", "personal") == "BANKID_ALL"

  async def test_returns_undefined_when_the_bank_has_no_decoupled_method(self, t: Transport) -> None:
    self.aspsps(t, [{"name": "Nordea", "country": "SE", "auth_methods": [{"name": "REDIRECT", "approach": "REDIRECT"}]}])
    assert await preferred_name("Nordea", "SE", "personal") is None

  async def test_returns_undefined_when_the_bank_is_not_found_in_the_aspsp_list(self, t: Transport) -> None:
    self.aspsps(t, [])
    assert await preferred_name("Handelsbanken", "SE", "business") is None

  async def test_get_preferred_auth_method_details_returns_the_full_method_so_the_connect_log_can_record_it(self, t: Transport) -> None:
    method = {"name": "BANKID", "approach": "DECOUPLED", "hidden_method": True, "psu_types": ["business"]}
    self.aspsps(t, [{"name": "Handelsbanken", "country": "SE", "auth_methods": [method]}])
    assert await get_preferred_auth_method_details("Handelsbanken", "SE", "business") == method

  async def test_start_authorization_sends_auth_method_in_the_request_body_when_provided(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"url": "https://bank.example/auth", "authorization_id": "auth-1"})
    await start_authorization("Handelsbanken", "SE", "https://app/cb", "state-1", "business", "BANKID")
    import json

    body = json.loads(t.calls[0][1]["body"])
    assert body["auth_method"] == "BANKID"
    assert body["psu_type"] == "business"

  async def test_start_authorization_omits_auth_method_when_none_is_provided(self, t: Transport) -> None:
    t.impl = lambda: ok_json({"url": "https://bank.example/auth", "authorization_id": "auth-1"})
    await start_authorization("Nordea", "SE", "https://app/cb", "state-1", "personal")
    import json

    assert "auth_method" not in json.loads(t.calls[0][1]["body"])
