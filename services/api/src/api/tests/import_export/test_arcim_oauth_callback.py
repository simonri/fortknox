"""Port of src/extensions/general/arcim-migration/__tests__/oauth-callback-state.test.ts (38),
oauth-callback-initiator.test.ts (8), connect-again-keeps-open-login.test.ts (4) and bl-lundify-activation.test.ts (11):
connecting a source system and the unauthenticated OAuth callback.

The provider client is replaced, as in the TS. The page's script object is written as JSON, so `cancelled: true` reads
`"cancelled":true`; the callback path has no /api prefix (the web app serves it), and the brand domains keep the TS's.
"""

import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from api.auth import oauth_flow_binding
from api.common.structured_errors import get_error_entry
from api.companies import branding
from api.migration_providers import connect_routes, provider_client, sie_routes
from api.migration_providers.provider_client import ConsentNotFoundError, ProviderCompanyMismatchError, ProviderTokenInvalidError
from api.settings import settings
from api.tests.import_export.arcim import APP_URL, CALLBACK_PATH, Fakes, LogSpy, context, json_of, make_request, text_of
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

BRAND_ORIGIN = "https://brand-d.accounted.se"
GENERIC_REJECTION = "Ingen giltig migrationssession hittades"
MIGRATION = "https://api.example.test/extensions/ext/arcim-migration"
NONCE = "cHJveHktbm9uY2UtMTIzNDU2Nzg="
REAL_BINDING = oauth_flow_binding.require_flow_initiator
OVERRIDE_URI = f"https://dev-tunnel.example.test{CALLBACK_PATH}"
CLIENT = (
  "create_consent",
  "get_consent",
  "list_consents",
  "generate_otc",
  "consume_oauth_state",
  "peek_oauth_state",
  "oauth_state_rejection_reason",
  "consent_holds_tokens",
  "move_open_logins",
  "mint_handoff",
  "consume_handoff",
  "get_auth_url",
  "exchange_auth_token",
  "submit_provider_token",
  "delete_consent",
)


def flow(**values: Any) -> dict[str, Any]:
  return {"consentId": "consent-1", "provider": "fortnox", "companyId": "company-1", "userId": "user-1", "origin": None, **values}


def handed_off(**values: Any) -> dict[str, Any]:
  return {**flow(origin=BRAND_ORIGIN), "providerCode": "stored-code", "providerError": None, **values}


def binding(ok: bool = True, reason: str = "", user: str | None = "user-1") -> Any:
  return SimpleNamespace(ok=ok, reason=reason, user_id=user)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  for name in CLIENT:
    fakes.patch(provider_client, name)
  fakes.list_consents.answer = []
  fakes.consent_holds_tokens.answer = False
  fakes.create_consent.answer = {"id": "consent-new"}
  fakes.generate_otc.answer = {"code": "otc-code-1", "consentId": "consent-new", "expiresAt": ""}
  fakes.get_auth_url.answer = "https://apps.fortnox.se/oauth-v1/auth?x=1"
  fakes.mint_handoff.answer = {"code": "fresh-handoff", "consentId": "consent-1", "expiresAt": ""}
  fakes.patch(branding, "resolve_brand_by_host")
  fakes.patch(oauth_flow_binding, "require_flow_initiator", binding())
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP_URL)
  for name in ("FORTNOX_REDIRECT_URI", "VISMA_REDIRECT_URI", "BJORN_LUNDEN_ACTIVATION_KEY"):
    monkeypatch.setattr(settings, name, "")
  return fakes


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(connect_routes, "module_log", spy)
  return spy


async def callback(params: dict[str, str], *, origin: str = APP_URL, headers: dict[str, str] | None = None) -> Response:
  return await connect_routes.callback(make_request(f"{origin}{CALLBACK_PATH}", params=params, headers=headers), None)


async def callback_html(params: dict[str, str], **options: Any) -> str:
  return text_of(await callback(params, **options))


async def connect(body: dict[str, Any], *, origin: str = APP_URL, headers: dict[str, str] | None = None) -> Response:
  return await connect_routes.connect(make_request(f"{origin}/extensions/ext/arcim-migration/connect", method="POST", body=body, headers=headers), context())


def fallback(html: str) -> Any:
  """Where the page goes when there is no opener."""
  assert "window.opener" in html
  match = re.search(r"window\.location\.replace\((\"(?:[^\"\\]|\\.)*\")\)", html)
  assert match, "callback HTML has no no-opener navigation"
  return urlsplit(json.loads(match[1]))


def params_of(url: Any) -> dict[str, str]:
  return {key: values[0] for key, values in parse_qs(url.query).items()}


@pytest.mark.usefixtures("log")
class TestWhiteLabelHandoff:
  @pytest.fixture(autouse=True)
  def _rows(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(origin=BRAND_ORIGIN)
    fakes.peek_oauth_state.answer = flow(origin=BRAND_ORIGIN)
    fakes.consume_handoff.answer = handed_off()

  async def test_completes_same_origin_connects_directly_and_targets_that_origin(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(origin=APP_URL)
    response = await callback({"state": "state", "code": "code"})
    html = text_of(response)
    assert response.status_code == 200
    assert not fakes.mint_handoff.calls
    assert fakes.exchange_auth_token.args == [("consent-1", "fortnox", "code", f"{APP_URL}{CALLBACK_PATH}")]
    assert f'}}, "{APP_URL}")' in html
    assert f"{APP_URL}/import?migration=connected" in html

  async def test_hands_off_without_a_session_or_exposing_the_provider_code(self, fakes: Fakes) -> None:
    fakes.require_flow_initiator.answer = binding(False, "no_session", None)
    response = await callback({"state": "one-time-state", "code": "secret-provider-code", "origin": "https://attacker.test"})
    assert response.status_code == 302
    assert response.headers["location"] == f"{BRAND_ORIGIN}{CALLBACK_PATH}?handoff=fresh-handoff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert len(fakes.consume_oauth_state.calls) == 1
    assert fakes.mint_handoff.calls == [(("consent-1", "user-1", BRAND_ORIGIN), {"provider_code": "secret-provider-code"})]
    assert not fakes.require_flow_initiator.calls
    assert not fakes.exchange_auth_token.calls
    assert "secret-provider-code" not in text_of(response)

  @pytest.mark.parametrize("provider", ["fortnox", "visma"])
  async def test_finishes_on_the_brand_with_stored_credentials_and_the_unchanged_redirect_uri(
    self, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, provider: str
  ) -> None:
    redirect_uri = f"{APP_URL}{CALLBACK_PATH}?configured=1"
    monkeypatch.setattr(settings, f"{provider.upper()}_REDIRECT_URI", redirect_uri)
    fakes.consume_handoff.answer = handed_off(provider=provider)
    injected = {
      "handoff": "fresh-handoff",
      "code": "injected-code",
      "error": "injected-error",
      "state": "injected-state",
      "provider": "bokio",
      "consentId": "other-consent",
    }
    html = await callback_html(injected, origin=BRAND_ORIGIN)
    assert fakes.consume_handoff.args == [("fresh-handoff", BRAND_ORIGIN)]
    assert not fakes.consume_oauth_state.calls
    assert not fakes.mint_handoff.calls
    ((_, initiator), options) = fakes.require_flow_initiator.calls[0]
    assert (initiator, options["flow"]) == ("user-1", "arcim-migration.callback")
    assert fakes.exchange_auth_token.args == [("consent-1", provider, "stored-code", redirect_uri)]
    assert f'}}, "{BRAND_ORIGIN}")' in html
    assert f"{BRAND_ORIGIN}/import?migration=connected" in html
    assert "window.close()" in html
    assert "injected" not in html

  async def test_hands_a_denial_off_and_shows_it_on_the_brand_without_exchanging(self, fakes: Fakes) -> None:
    first = await callback({"state": "state", "error": "access_denied"})
    assert first.status_code == 302
    # The denial carries no code, so hop 1 reads the state without spending it.
    assert fakes.peek_oauth_state.args == [("state",)]
    assert not fakes.consume_oauth_state.calls
    provider_error = fakes.mint_handoff.calls[0][1]["provider_error"]
    assert "Du avbröt anslutningen" in provider_error
    assert not fakes.require_flow_initiator.calls
    fakes.consume_handoff.answer = handed_off(providerCode=None, providerError=provider_error)
    html = await callback_html({"handoff": "fresh-handoff"}, origin=BRAND_ORIGIN)
    assert len(fakes.require_flow_initiator.calls) == 1
    assert "Du avbröt anslutningen" in html
    # The cancel survives the handoff, so the wizard counts it apart from a provider error.
    assert '"cancelled":true' in html
    assert f'}}, "{BRAND_ORIGIN}")' in html
    assert f"{BRAND_ORIGIN}/import?migration=error" in html
    assert "window.close" not in html
    assert not fakes.exchange_auth_token.calls

  async def test_embeds_provider_error_text_safely_in_html_and_script(self, fakes: Fakes) -> None:
    fakes.consume_handoff.answer = handed_off(providerCode=None, providerError="</script><img src=x onerror=alert(1)>")
    html = await callback_html({"handoff": "fresh-handoff"}, origin=BRAND_ORIGIN)
    assert "<img" not in html
    assert "\\u003c/script>" in html
    assert "&lt;/script&gt;" in html

  async def test_rejects_a_replayed_first_hop_before_minting_a_second_handoff(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.once = [flow(origin=BRAND_ORIGIN), None]
    assert (await callback({"state": "state", "code": "code"})).status_code == 302
    assert GENERIC_REJECTION in await callback_html({"state": "state", "code": "code"})
    assert len(fakes.mint_handoff.calls) == 1

  async def test_rejects_replayed_handoffs_after_exactly_one_exchange(self, fakes: Fakes) -> None:
    fakes.consume_handoff.once = [handed_off(), None]
    await callback({"handoff": "fresh-handoff"}, origin=BRAND_ORIGIN)
    assert GENERIC_REJECTION in await callback_html({"handoff": "fresh-handoff"}, origin=BRAND_ORIGIN)
    assert len(fakes.exchange_auth_token.calls) == 1

  @pytest.mark.parametrize("token", ["expired", "unknown", "wrong-origin"])
  async def test_rejects_dead_handoffs_without_exchanging(self, fakes: Fakes, token: str) -> None:
    fakes.consume_handoff.answer = None
    assert GENERIC_REJECTION in await callback_html({"handoff": token}, origin=BRAND_ORIGIN)
    assert not fakes.exchange_auth_token.calls
    assert not fakes.require_flow_initiator.calls

  @pytest.mark.parametrize("reason", ["no_session", "mismatch"])
  async def test_refuses_hop_2_for_another_session_provider_errors_included(self, fakes: Fakes, reason: str) -> None:
    fakes.require_flow_initiator.answer = binding(False, reason, "other-user")
    for provider_error in (None, "provider rejected"):
      fakes.consume_handoff.answer = handed_off(providerError=provider_error)
      html = await callback_html({"handoff": "token"}, origin=BRAND_ORIGIN)
      assert "arcim-oauth-error" in html
      assert "consent-1" not in html
      assert "provider rejected" not in html
    assert not fakes.exchange_auth_token.calls

  async def test_refuses_a_legacy_row_with_no_initiator_before_minting_a_handoff(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(origin=BRAND_ORIGIN, userId=None)
    assert GENERIC_REJECTION in await callback_html({"state": "state", "code": "code"})
    assert not fakes.mint_handoff.calls

  @pytest.mark.parametrize(
    ("origin", "known_brand", "expected"),
    [
      (APP_URL, False, APP_URL),
      (BRAND_ORIGIN, True, BRAND_ORIGIN),
      ("https://unknown.accounted.se", False, APP_URL),
      ("http://brand-d.accounted.se", True, APP_URL),
      ("https://brand-d.accounted.se:444", True, APP_URL),
    ],
  )
  @pytest.mark.parametrize("named_by", ["host", "origin-header"])
  async def test_connect_stores_only_an_allowed_origin(self, fakes: Fakes, origin: str, known_brand: bool, expected: str, named_by: str) -> None:
    """Accounted read the Host header; the web app calls the API cross-origin, so its Origin header names the page."""
    fakes.resolve_brand_by_host.answer = SimpleNamespace(domain="brand-d.accounted.se") if known_brand else None
    body = {"provider": "fortnox", "origin": "https://attacker.test"}
    if named_by == "host":
      response = await connect(body, origin=origin)
    else:
      response = await connect(body, origin="https://api.example.test", headers={"origin": origin})
    assert response.status_code == 200
    assert fakes.generate_otc.args == [("consent-new", "user-1", expected)]

  @pytest.mark.parametrize(("host", "expected"), [("brand-d.accounted.se", BRAND_ORIGIN), ("unknown.accounted.se", APP_URL), ("invalid host", APP_URL)])
  async def test_reconnect_records_the_validated_request_host(self, fakes: Fakes, host: str, expected: str) -> None:
    fakes.resolve_brand_by_host.answer = lambda value, **_: SimpleNamespace(domain=value) if value == "brand-d.accounted.se" else None
    fakes.list_consents.answer = [{"id": "consent-1", "provider": "fortnox", "status": 1}]
    response = await connect({"provider": "fortnox", "reconnect": True}, headers={"host": host})
    assert response.status_code == 200
    assert fakes.generate_otc.args == [("consent-1", "user-1", expected)]


class TestStateBinding:
  async def test_a_forged_state_never_reaches_token_exchange(self, fakes: Fakes) -> None:
    html = await callback_html({"code": "provider-auth-code", "state": "eyJjb25zZW50SWQiOiJ2aWN0aW0tY29uc2VudC1pZCJ9"})
    assert not fakes.exchange_auth_token.calls
    assert GENERIC_REJECTION in html
    assert "victim-consent-id" not in html
    assert "eyJjb25z" not in html

  async def test_an_expired_state_reads_like_a_forged_one(self, fakes: Fakes) -> None:
    assert GENERIC_REJECTION in await callback_html({"code": "provider-auth-code", "state": "expired-token"})
    assert not fakes.exchange_auth_token.calls

  async def test_a_replayed_state_buys_nothing(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.once = [flow(), None]
    first = await callback_html({"code": "provider-auth-code", "state": "one-time-token"})
    second = await callback_html({"code": "provider-auth-code", "state": "one-time-token"})
    assert "Anslutningen lyckades" in first
    assert GENERIC_REJECTION in second
    assert len(fakes.exchange_auth_token.calls) == 1
    assert fakes.consume_oauth_state.args == [("one-time-token",), ("one-time-token",)]

  async def test_consent_and_provider_come_from_the_row_never_the_query(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(consentId="consent-owned-by-caller", provider="visma")
    html = await callback_html({"code": "provider-auth-code", "state": "token", "consentId": "victim-consent-id", "provider": "fortnox"})
    assert fakes.exchange_auth_token.args == [("consent-owned-by-caller", "visma", "provider-auth-code", f"{APP_URL}{CALLBACK_PATH}")]
    assert "consent-owned-by-caller" in html


class TestFullPageFallback:
  async def test_sends_a_successful_connect_back_with_the_consent_id(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow()
    target = fallback(await callback_html({"code": "provider-auth-code", "state": "one-time-token"}))
    assert (f"{target.scheme}://{target.netloc}", target.path) == (APP_URL, "/import")
    assert params_of(target) == {"migration": "connected", "consentId": "consent-1"}

  async def test_carries_the_nonce_on_both_popup_scripts(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.once = [flow(), None]
    for kind in ("arcim-oauth-success", "arcim-oauth-error"):
      html = await callback_html({"code": "provider-auth-code", "state": "one-time-token"}, headers={"x-nonce": NONCE})
      assert kind in html
      assert f'<script nonce="{NONCE}">' in html

  async def test_sends_a_failure_back_with_the_reason(self, fakes: Fakes) -> None:
    query = params_of(fallback(await callback_html({"code": "provider-auth-code", "state": "forged-token"})))
    assert query["migration"] == "error"
    assert GENERIC_REJECTION in query["reason"]
    # A rejected state is a failure, not the customer cancelling.
    assert "cancelled" not in query

  async def test_includes_the_consent_id_when_a_provider_error_can_be_resumed(self, fakes: Fakes) -> None:
    fakes.peek_oauth_state.answer = flow()
    html = await callback_html({"error": "access_denied", "error_description": "User denied consent", "state": "one-time-token"})
    query = params_of(fallback(html))
    assert (query["migration"], query["consentId"], query["cancelled"]) == ("error", "consent-1", "1")
    assert not fakes.exchange_auth_token.calls


class TestRedirectUriSymmetry:
  @pytest.fixture(autouse=True)
  def _override(self, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FORTNOX_REDIRECT_URI", OVERRIDE_URI)

  async def test_authorize_passes_the_override(self, fakes: Fakes) -> None:
    assert (await connect({"provider": "fortnox"})).status_code == 200
    # A first connect never asks for the voucher-attachment scopes: they carry a Fortnox licence requirement.
    assert fakes.get_auth_url.calls == [(("fortnox", "otc-code-1", OVERRIDE_URI), {"document_scopes": None})]

  async def test_reconnect_asks_for_the_attachment_scopes_only_when_the_underlag_flow_does(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [{"id": "consent-1", "provider": "fortnox", "status": 1}]
    for asked, body in ((True, {"documentScopes": True}), (False, {})):
      assert (await connect({"provider": "fortnox", "reconnect": True, **body})).status_code == 200
      assert fakes.get_auth_url.calls[-1] == (("fortnox", "otc-code-1", OVERRIDE_URI), {"document_scopes": asked})

  async def test_exchange_passes_the_same_override(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(consentId="consent-new")
    await callback({"code": "provider-auth-code", "state": "one-time-token"})
    assert fakes.exchange_auth_token.args == [("consent-new", "fortnox", "provider-auth-code", OVERRIDE_URI)]


class TestPopup:
  async def test_the_error_popup_stays_open(self, fakes: Fakes) -> None:
    html = await callback_html({"code": "provider-auth-code", "state": "bad-token"})
    assert "Anslutningen misslyckades" in html
    assert "window.close" not in html

  async def test_the_success_popup_closes(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow()
    html = await callback_html({"code": "provider-auth-code", "state": "one-time-token"})
    assert "Anslutningen lyckades" in html
    assert "window.close()" in html


class TestPreviewConsentOracle:
  async def test_scopes_the_consent_read_to_the_callers_company(self, fakes: Fakes) -> None:
    fakes.get_consent.answer = {"id": "consent-1", "status": 5, "provider": "fortnox"}
    await sie_routes.preview(make_request(f"{MIGRATION}/preview", params={"consentId": "consent-1"}), context())
    assert fakes.get_consent.args == [("consent-1", "company-1")]

  async def test_another_companys_consent_is_a_404_without_a_status(self, fakes: Fakes) -> None:
    fakes.get_consent.answer = ConsentNotFoundError()
    response = await sie_routes.preview(make_request(f"{MIGRATION}/preview", params={"consentId": "other-tenants-consent"}), context())
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert not {"status", "provider"} & set(error.get("details") or {})


class TestSpentCallbackUrl:
  @pytest.mark.parametrize("row", [flow(), None])
  async def test_sends_no_store_and_replaces_history(self, fakes: Fakes, row: Any) -> None:
    """The callback URL is single use: a Back or a reload onto it can only fail, whether it connected or was refused."""
    fakes.consume_oauth_state.answer = row
    response = await callback({"code": "provider-auth-code", "state": "one-time-token"})
    html = text_of(response)
    assert response.headers["cache-control"] == "no-store"
    assert "window.location.replace(" in html
    assert "window.location.href" not in html
    assert (GENERIC_REJECTION in html) is (row is None)


class TestCancelKeepsTheState:
  CANCEL_SENTENCE = "Du avbröt anslutningen i leverantörens inloggning"

  @pytest.fixture
  def state_row(self, fakes: Fakes) -> None:
    """One provider_otc row with the code S: a consume spends it, a peek does not."""
    spent: list[str] = []

    def consume(state: str) -> Any:
      if state != "S" or spent:
        return None
      spent.append(state)
      return flow()

    fakes.peek_oauth_state.answer = lambda state: flow() if state == "S" and not spent else None
    fakes.consume_oauth_state.answer = consume

  async def answer(self, params: dict[str, str]) -> tuple[Any, ...]:
    response = await callback(params, headers={"x-nonce": NONCE})
    return response.status_code, list(response.headers.items()), text_of(response)

  @pytest.mark.usefixtures("state_row")
  async def test_reads_the_state_without_spending_it(self, fakes: Fakes) -> None:
    html = await callback_html({"error": "access_denied", "state": "S"})
    assert fakes.peek_oauth_state.args == [("S",)]
    assert not fakes.consume_oauth_state.calls
    assert not fakes.exchange_auth_token.calls
    assert self.CANCEL_SENTENCE in html
    assert '"cancelled":true' in html

  @pytest.mark.usefixtures("state_row")
  @pytest.mark.parametrize(("error", "level"), [("access_denied", "warn"), ("server_error", "error")])
  async def test_a_cancel_is_a_warning_and_a_provider_error_an_error(self, log: LogSpy, error: str, level: str) -> None:
    await callback_html({"error": error, "state": "S"})
    assert [bool(log.of(name)) for name in ("warn", "error")] == [level == "warn", level == "error"]

  @pytest.mark.usefixtures("state_row")
  async def test_the_same_cancel_delivered_twice_reads_the_same(self, fakes: Fakes) -> None:
    for _ in range(2):
      html = await callback_html({"error": "access_denied", "state": "S"})
      assert self.CANCEL_SENTENCE in html
      assert GENERIC_REJECTION not in html
    assert not fakes.oauth_state_rejection_reason.calls

  @pytest.mark.usefixtures("state_row")
  async def test_cancel_back_and_approve_connects_with_the_same_state(self, fakes: Fakes) -> None:
    assert self.CANCEL_SENTENCE in await callback_html({"error": "access_denied", "state": "S"})
    assert "Anslutningen lyckades" in await callback_html({"code": "C", "state": "S"})
    assert fakes.exchange_auth_token.args == [("consent-1", "fortnox", "C", f"{APP_URL}{CALLBACK_PATH}")]
    # The approval spent the state: it is still one-time for the exchange.
    assert GENERIC_REJECTION in await callback_html({"code": "C", "state": "S"})
    assert len(fakes.exchange_auth_token.calls) == 1

  @pytest.mark.usefixtures("state_row")
  async def test_names_the_licences_when_fortnox_refuses_a_first_connect(self, fakes: Fakes) -> None:
    refusal = {"error": "error_missing_license", "error_description": "Resource owner is not licensed for the requested scope(s).", "state": "S"}
    html = await callback_html(refusal)
    assert "Fortnox-företaget du loggade in på saknar licens för något som Fortknox läser vid flytten" in html
    assert "Bokföring och Kundfaktura (eller Order)" in html
    assert "Resource owner is not licensed" not in html
    assert '"cancelled":false' in html
    assert fakes.consent_holds_tokens.args == [("consent-1",)]
    assert not fakes.exchange_auth_token.calls
    # The state is kept: logging in again to the right company finishes the flow.
    assert "Anslutningen lyckades" in await callback_html({"code": "C", "state": "S"})

  @pytest.mark.usefixtures("state_row")
  async def test_names_no_licence_when_the_login_renews_a_connection(self, fakes: Fakes) -> None:
    fakes.consent_holds_tokens.answer = True
    refusal = {"error": "error_missing_license", "error_description": "Resource owner is not licensed for the requested scope(s).", "state": "S"}
    html = await callback_html(refusal)
    assert "Fortnox-företaget saknar licens för något som Fortknox bad om att få läsa" in html
    assert "Anslutningen du redan har påverkas inte" in html
    assert "Kundfaktura" not in html
    assert "SIE-filer" not in html
    assert not fakes.exchange_auth_token.calls

  @pytest.mark.usefixtures("state_row", "fakes")
  async def test_keeps_the_integration_sentence_for_the_app_licence(self) -> None:
    refusal = {"error": "error_missing_app_license", "error_description": "Resource owner does not have enough licenses.", "state": "S"}
    assert "Fortnox Integration" in await callback_html(refusal)

  async def test_a_cancel_with_an_unknown_state_gets_the_generic_rejection(self, fakes: Fakes) -> None:
    fakes.oauth_state_rejection_reason.answer = "unknown"
    cancelled = await self.answer({"error": "access_denied", "state": "never-minted"})
    html = cancelled[2]
    assert GENERIC_REJECTION in html
    assert self.CANCEL_SENTENCE not in html
    assert '"cancelled":false' in html
    assert "never-minted" not in html
    assert "consentId" not in html
    assert not fakes.require_flow_initiator.calls
    assert not fakes.exchange_auth_token.calls
    # A dead state reads the same whether the callback carried a cancel or a code.
    assert cancelled == await self.answer({"code": "C", "state": "never-minted"})

  async def test_logs_why_a_state_was_dead_and_answers_every_reason_alike(self, fakes: Fakes, log: LogSpy) -> None:
    answers = []
    for reason in ("used", "expired", "unknown"):
      fakes.oauth_state_rejection_reason.answer = reason
      answers.append(await self.answer({"code": "C", "state": "dead-state"}))
      assert fakes.oauth_state_rejection_reason.args[-1] == ("dead-state",)
      assert log.of("error")[-1] == ("OAuth callback state rejected", {"hasCode": True, "stateLength": 10, "reason": reason})
    assert GENERIC_REJECTION in answers[0][2]
    assert answers[0] == answers[1] == answers[2]

  async def test_looks_a_rejected_handoff_up_by_its_own_token(self, fakes: Fakes, log: LogSpy) -> None:
    fakes.oauth_state_rejection_reason.answer = "handoff"
    assert GENERIC_REJECTION in await callback_html({"handoff": "handoff-token", "state": "injected"})
    assert fakes.oauth_state_rejection_reason.args == [("handoff-token",)]
    assert log.of("error")[-1][1]["reason"] == "handoff"


class TestCompletingSessionIsTheInitiator:
  """oauth-callback-initiator.test.ts: the real binding check, against the session's user."""

  @pytest.fixture(autouse=True)
  def _real_binding(self, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oauth_flow_binding, "require_flow_initiator", REAL_BINDING)
    fakes.patch(connect_routes, "_session_user_id", "user-1")
    fakes.consume_oauth_state.answer = flow()

  async def test_finalises_for_the_user_who_started_the_flow(self, fakes: Fakes) -> None:
    assert "Anslutningen lyckades" in await callback_html({"code": "provider-auth-code", "state": "otc"})
    assert fakes.exchange_auth_token.args == [("consent-1", "fortnox", "provider-auth-code", f"{APP_URL}{CALLBACK_PATH}")]

  async def test_refuses_another_signed_in_user_without_exchanging(self, fakes: Fakes) -> None:
    fakes._session_user_id.answer = "user-2"
    html = await callback_html({"code": "provider-auth-code", "state": "otc"})
    assert not fakes.exchange_auth_token.calls
    assert "Anslutningen misslyckades" in html
    assert "annat användarkonto" in html
    # The refused party learns nothing about the consent it tried to complete.
    assert "consent-1" not in html
    assert "window.close" not in html

  async def test_refuses_no_session_at_all_and_asks_for_a_fresh_connect(self, fakes: Fakes) -> None:
    fakes._session_user_id.answer = None
    html = await callback_html({"code": "provider-auth-code", "state": "otc"})
    assert not fakes.exchange_auth_token.calls
    assert fakes.consume_oauth_state.args == [("otc",)]
    assert "Logga in och starta om anslutningen" in html
    assert "consent-1" not in html

  async def test_refuses_a_row_that_records_no_initiator(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(userId=None)
    html = await callback_html({"code": "provider-auth-code", "state": "otc"})
    assert not fakes.exchange_auth_token.calls
    assert not fakes._session_user_id.calls
    assert GENERIC_REJECTION in html

  async def test_reports_tokens_for_the_wrong_company_and_never_claims_success(self, fakes: Fakes) -> None:
    fakes.exchange_auth_token.answer = ProviderCompanyMismatchError("5560160680", "5567037485", "Annat Bolag AB")
    html = await callback_html({"code": "provider-auth-code", "state": "otc"})
    assert "Anslutningen misslyckades" in html
    assert "Anslutningen gäller Annat Bolag AB (org.nr 556703-7485)" in html
    assert "(org.nr 556016-0680)" in html
    assert "Lägg till företag" in html
    assert "Anslutningen lyckades" not in html
    # An enskild firma's org number is a personnummer, and URLs are logged.
    reason = params_of(fallback(html))["reason"]
    assert "Lägg till företag" in reason
    assert not re.search(r"556703|556016|Annat Bolag", reason)


class TestSubmitTokenForAnotherCompany:
  async def test_answers_422_naming_the_company_and_the_way_to_add_it(self, fakes: Fakes) -> None:
    fakes.submit_provider_token.answer = ProviderCompanyMismatchError("5560160680", "5567037485", "Annat Bolag AB")
    body = {"consentId": "consent-1", "provider": "bokio", "apiToken": "token", "companyId": "bokio-company"}
    response = await connect_routes.submit_token(make_request(f"{MIGRATION}/submit-token", method="POST", body=body), context())
    error = json_of(response)["error"]
    assert (response.status_code, error["code"]) == (422, "PROVIDER_COMPANY_MISMATCH")
    assert "Annat Bolag AB (org.nr 556703-7485)" in error["message"]
    assert "Lägg till företag" in error["message"]
    assert "Add company" in error["message_en"]
    assert (error["details"]["expectedOrgNumber"], error["details"]["actualOrgNumber"]) == ("5560160680", "5567037485")


class TestConnectRecordsTheInitiator:
  async def test_binds_a_first_connect_to_the_caller(self, fakes: Fakes) -> None:
    assert (await connect({"provider": "fortnox"})).status_code == 200
    assert fakes.generate_otc.args == [("consent-new", "user-1", APP_URL)]

  async def test_binds_a_reconnect_to_the_caller_too(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [{"id": "consent-1", "provider": "fortnox", "status": 1}]
    assert (await connect({"provider": "fortnox", "reconnect": True})).status_code == 200
    assert fakes.generate_otc.args == [("consent-1", "user-1", APP_URL)]


def pending(consent_id: str) -> dict[str, Any]:
  return {"id": consent_id, "provider": "fortnox", "status": 0}


class TestConnectClickedAgain:
  @pytest.fixture(autouse=True)
  def _state(self, fakes: Fakes) -> None:
    fakes.get_auth_url.answer = "https://apps.fortnox.se/oauth-v1/auth?state=state-2"
    fakes.move_open_logins.answer = 1

  async def test_moves_the_open_login_before_the_old_attempt_is_deleted(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [pending("consent-open")]
    body = json_of(await connect({"provider": "fortnox"}))
    assert len(fakes.create_consent.calls) == 1
    assert fakes.move_open_logins.args == [(["consent-open"], "consent-new")]
    assert fakes.delete_consent.args == [("consent-open",)]
    # Deleting a consent deletes its state rows.
    assert fakes.order.index("move_open_logins") < fakes.order.index("delete_consent")
    assert fakes.generate_otc.args == [("consent-new", "user-1", APP_URL)]
    assert (body["consentId"], body["authType"]) == ("consent-new", "oauth")
    assert "state=state-2" in body["authUrl"]

  async def test_cleans_up_every_earlier_attempt(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [pending("consent-b"), pending("consent-a")]
    await connect({"provider": "fortnox"})
    assert fakes.move_open_logins.args == [(["consent-b", "consent-a"], "consent-new")]
    assert fakes.delete_consent.args == [("consent-b",), ("consent-a",)]

  async def test_still_starts_when_nothing_could_be_moved(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [pending("consent-abandoned")]
    fakes.move_open_logins.answer = 0
    body = json_of(await connect({"provider": "fortnox"}))
    assert fakes.delete_consent.args == [("consent-abandoned",)]
    assert (body["consentId"], body["authType"]) == ("consent-new", "oauth")

  async def test_moves_nothing_on_a_first_connect(self, fakes: Fakes) -> None:
    body = json_of(await connect({"provider": "fortnox"}))
    assert not fakes.move_open_logins.calls
    assert not fakes.delete_consent.calls
    assert body["consentId"] == "consent-new"


ACTIVATION_KEY = "11111111-2222-4333-8444-555555555555"
USER_KEY = "1f0e2d3c-4b5a-4c6d-8e7f-0a1b2c3d4e5f"


class TestLundifyConnect:
  @pytest.fixture(autouse=True)
  def _consent(self, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    fakes.create_consent.answer = {"id": "consent-bl"}
    fakes.generate_otc.answer = {"code": "otc-code"}
    monkeypatch.setattr(settings, "BJORN_LUNDEN_ACTIVATION_KEY", ACTIVATION_KEY)

  async def test_hands_out_an_activation_url_bound_to_a_fresh_state(self, fakes: Fakes) -> None:
    response = await connect({"provider": "bjornlunden"})
    body = json_of(response)
    assert (response.status_code, body["authType"], body["consentId"]) == (200, "token", "consent-bl")
    assert fakes.generate_otc.args == [("consent-bl", "user-1", APP_URL)]
    callback_url = quote(f"{APP_URL}{CALLBACK_PATH}", safe="-_.!~*'()")
    assert body["activationUrl"] == f"https://lundify.com/activate-integration/{ACTIVATION_KEY}/{callback_url}?extra=otc-code"
    assert not fakes.get_auth_url.calls

  async def test_keeps_the_manual_path_without_an_activation_key(self, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BJORN_LUNDEN_ACTIVATION_KEY", "")
    body = json_of(await connect({"provider": "bjornlunden"}))
    assert body["authType"] == "token"
    assert "activationUrl" not in body
    assert not fakes.generate_otc.calls

  async def test_offers_the_url_on_reconnect_against_the_stale_consent(self, fakes: Fakes) -> None:
    fakes.list_consents.answer = [{"id": "consent-stale", "provider": "bjornlunden", "status": 1}]
    fakes.generate_otc.answer = {"code": "otc-2"}
    body = json_of(await connect({"provider": "bjornlunden", "reconnect": True}))
    assert (body["consentId"], body["authType"], body["reconnect"]) == ("consent-stale", "token", True)
    assert fakes.generate_otc.args == [("consent-stale", "user-1", APP_URL)]
    assert "?extra=otc-2" in body["activationUrl"]
    assert not fakes.create_consent.calls

  async def test_hands_no_other_token_provider_a_url(self, fakes: Fakes) -> None:
    body = json_of(await connect({"provider": "bokio"}))
    assert body["authType"] == "token"
    assert "activationUrl" not in body
    assert not fakes.generate_otc.calls


class TestLundifyCallback:
  @pytest.fixture(autouse=True)
  def _state(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(consentId="consent-bl", provider="bjornlunden", origin=APP_URL)

  async def test_stores_the_user_key_through_submit_provider_token(self, fakes: Fakes) -> None:
    response = await callback({"publicKey": USER_KEY, "extra": "otc-code"})
    html = text_of(response)
    assert response.status_code == 200
    # `extra` IS the state: the same atomic consumption.
    assert fakes.consume_oauth_state.args == [("otc-code",)]
    assert fakes.require_flow_initiator.calls[0][0][1] == "user-1"
    # The owner is the consent's company read server-side, never anything from the query.
    assert fakes.submit_provider_token.args == [("consent-bl", "bjornlunden", "client_credentials", USER_KEY, "company-1")]
    assert not fakes.exchange_auth_token.calls
    assert "arcim-oauth-success" in html
    assert f"{APP_URL}/import?migration=connected&consentId=consent-bl" in html

  @pytest.mark.parametrize(
    ("message", "kind", "code"),
    [("no scopes", "integration-not-activated", "BL_INTEGRATION_NOT_ACTIVATED"), ("HTTP 500", "company-key-not-found", "BL_COMPANY_KEY_NOT_FOUND")],
  )
  async def test_shows_the_registry_sentence(self, fakes: Fakes, message: str, kind: Any, code: str) -> None:
    fakes.submit_provider_token.answer = ProviderTokenInvalidError(message, kind)
    html = await callback_html({"publicKey": USER_KEY, "extra": "otc-code"})
    entry = get_error_entry(code)
    assert entry
    assert "arcim-oauth-error" in html
    assert entry.message_sv in html
    assert message not in html

  async def test_rejects_a_public_key_without_our_state(self, fakes: Fakes) -> None:
    assert "saknade code eller state" in await callback_html({"publicKey": USER_KEY})
    assert not fakes.consume_oauth_state.calls
    assert not fakes.submit_provider_token.calls

  async def test_rejects_a_forged_or_replayed_extra(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = None
    assert GENERIC_REJECTION in await callback_html({"publicKey": USER_KEY, "extra": "forged"})
    assert not fakes.submit_provider_token.calls
    assert not fakes.require_flow_initiator.calls

  async def test_refuses_a_session_that_is_not_the_initiator(self, fakes: Fakes) -> None:
    fakes.require_flow_initiator.answer = binding(False, "mismatch", "other-user")
    html = await callback_html({"publicKey": USER_KEY, "extra": "otc-code"})
    assert oauth_flow_binding.FLOW_INITIATOR_MISMATCH_MESSAGE in html
    assert not fakes.submit_provider_token.calls

  async def test_a_public_key_does_not_override_an_oauth_code(self, fakes: Fakes) -> None:
    fakes.consume_oauth_state.answer = flow(consentId="consent-bl", origin=APP_URL)
    await callback({"code": "oauth-code", "state": "otc-code", "publicKey": USER_KEY, "extra": "other"})
    assert fakes.consume_oauth_state.args == [("otc-code",)]
    assert fakes.exchange_auth_token.args == [("consent-bl", "fortnox", "oauth-code", f"{APP_URL}{CALLBACK_PATH}")]
    assert not fakes.submit_provider_token.calls
