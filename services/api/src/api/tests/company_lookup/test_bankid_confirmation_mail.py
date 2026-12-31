"""The BankID signup's confirmation mail (port of src/extensions/general/tic/__tests__/bankid-confirmation-mail.test.ts), over the real
trusted-origin rules. Accounted's hashed_token of a magic link is the ticket of an Auth0 email-verification link."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.auth import identity as identity_module
from api.auth.identity import Auth0ManagementProvider, IdentityError, InMemoryIdentityProvider
from api.companies import service as companies_service
from api.companies import trusted_origin
from api.companies.service import BrandResult
from api.company_lookup.tic.bankid_confirmation_mail import BankIdConfirmationMail, build_confirmation_url, send_bankid_signup_confirmation
from api.mailer.service import SendEmailResult
from api.settings import settings
from api.tests.auth.mail_doubles import Mailer
from api.tests.auth.mail_doubles import mailer as mailer
from api.tests.auth.tenancy_doubles import make_brand

CANONICAL = "https://app.gnubok.se"
BRAND_HOST = "app.testbrand.example"
TESTBRAND = make_brand(domain=BRAND_HOST, auth_email_from="noreply@post.testbrand.example", sender_domain_status="verified")
NOT_FOUND = BrandResult(brand=None, lookup_failed=False)
LOOKUP_FAILED = BrandResult(brand=None, lookup_failed=True)
SUB = "auth0|bankid-1"
EMAIL = "fresh@example.com"


def test_the_confirmation_url_carries_the_ticket_on_the_resolved_origin() -> None:
  assert build_confirmation_url(f"https://{BRAND_HOST}", "tok") == f"https://{BRAND_HOST}/auth/callback?token_hash=tok&type=magiclink"


class Registry:
  """The brands table: one registered host, or the answers queued."""

  def __init__(self) -> None:
    self.answers: list[BrandResult] = []

  async def resolve(self, host: str, **_kwargs: Any) -> BrandResult:
    if self.answers:
      return self.answers.pop(0)
    return BrandResult(brand=TESTBRAND, lookup_failed=False) if host == BRAND_HOST else NOT_FOUND


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
  registry = Registry()
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", CANONICAL)
  monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", registry.resolve)
  monkeypatch.setattr(companies_service, "resolve_brand_result_by_host", registry.resolve)
  return registry


@pytest.fixture(autouse=True)
def account(idp: InMemoryIdentityProvider, registry: Registry) -> None:
  idp.add_user(SUB, EMAIL, email_verified=False)


async def send(host: str) -> BankIdConfirmationMail:
  return await send_bankid_signup_confirmation(sub=SUB, email=EMAIL, host=host)


def link_in(mailer: Mailer) -> str:
  return next(word for word in (mailer.sent[0].text or "").split() if "/auth/callback" in word)


@pytest.mark.asyncio
class TestSendBankIdSignupConfirmation:
  async def test_mails_the_ticket_to_the_typed_address_and_never_returns_it(self, idp: InMemoryIdentityProvider, mailer: Mailer) -> None:
    assert await send("app.gnubok.se") == BankIdConfirmationMail(ok=True)
    assert idp.calls_to("create_email_verification_ticket") == [(SUB, {"result_url": f"{CANONICAL}/login"})]
    (mail,) = mailer.sent
    assert (mail.to, mail.subject) == (EMAIL, "Bekräfta din e-postadress")
    assert "BankID" in (mail.text or "")
    link = urlsplit(link_in(mailer))
    assert f"{link.scheme}://{link.netloc}{link.path}" == f"{CANONICAL}/auth/callback"
    query = parse_qs(link.query)
    assert query["type"] == ["magiclink"]
    assert query["token_hash"][0].startswith("ticket-")
    # The platform's sender: no brand on the canonical host.
    assert (mail.from_name, mail.from_address) == (None, None)

  async def test_links_to_and_sends_in_the_brand_of_a_registered_host(self, idp: InMemoryIdentityProvider, mailer: Mailer) -> None:
    assert (await send(BRAND_HOST)).ok
    (mail,) = mailer.sent
    assert (mail.from_name, mail.from_address, mail.reply_to) == ("Testbrand", "noreply@post.testbrand.example", "support@testbrand.example")
    assert link_in(mailer).startswith(f"https://{BRAND_HOST}/auth/callback?token_hash=ticket-")
    assert idp.calls_to("create_email_verification_ticket")[0][1] == {"result_url": f"https://{BRAND_HOST}/login"}
    assert "fortknox" not in mail.html.lower()

  @pytest.mark.parametrize("host", ["evil.example", f"{BRAND_HOST}.evil.example", f"{BRAND_HOST}:8443", f"{BRAND_HOST}@evil.example", ""])
  async def test_an_unknown_host_gets_a_canonical_link_and_sender(self, mailer: Mailer, host: str) -> None:
    assert (await send(host)).ok
    (mail,) = mailer.sent
    assert link_in(mailer).startswith(f"{CANONICAL}/auth/callback?token_hash=ticket-")
    assert "evil.example" not in (mail.text or "") and ":8443" not in (mail.text or "")
    assert (mail.from_name, mail.from_address) == (None, None)

  @pytest.mark.parametrize("reads", [[LOOKUP_FAILED], [BrandResult(brand=TESTBRAND, lookup_failed=False), LOOKUP_FAILED]])
  async def test_refuses_before_making_a_ticket_when_the_registry_cannot_be_read(
    self, idp: InMemoryIdentityProvider, mailer: Mailer, registry: Registry, reads: list[BrandResult]
  ) -> None:
    """Whether the origin's read fails or the sender's after it: never platform-branded mail with a brand link."""
    registry.answers = reads
    result = await send(BRAND_HOST)
    assert (result.ok, result.step) == (False, "resolve_origin")
    assert (idp.calls_to("create_email_verification_ticket"), mailer.sent) == ([], [])

  async def test_still_sends_canonical_mail_when_the_brand_read_fails_there(self, mailer: Mailer, registry: Registry) -> None:
    registry.answers = [LOOKUP_FAILED]
    assert (await send("app.gnubok.se")).ok
    assert link_in(mailer).startswith(CANONICAL)
    assert mailer.sent[0].from_name is None

  async def test_reports_a_ticket_failure_without_sending(self, idp: InMemoryIdentityProvider, mailer: Mailer) -> None:
    idp.fail["create_email_verification_ticket"] = IdentityError("link boom", code="x")
    assert await send("") == BankIdConfirmationMail(ok=False, step="generate_link", message="link boom")
    assert mailer.sent == []

  async def test_reports_a_send_failure_so_the_signup_is_rolled_back(self, mailer: Mailer) -> None:
    mailer.result = SendEmailResult(success=False, error="Email service not configured")
    assert await send("") == BankIdConfirmationMail(ok=False, step="send", message="Email service not configured")


@pytest.mark.asyncio
class TestAuth0Ticket:
  @pytest.fixture
  def auth0(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The Management API: what it was asked, and what it answers the ticket request."""
    api: dict[str, Any] = {"asked": [], "answer": {"ticket": "https://tenant.example/u/email-verification?ticket=abc#"}}

    def handler(request: httpx.Request) -> httpx.Response:
      if request.url.path == "/oauth/token":
        return httpx.Response(200, json={"access_token": "t"})
      api["asked"].append((request.method, request.url.path, request.content))
      return httpx.Response(201, json=api["answer"])

    real = httpx.AsyncClient
    monkeypatch.setattr(identity_module.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs))
    return api

  async def test_asks_the_management_api_for_a_verification_ticket(self, auth0: dict[str, Any]) -> None:
    provider = Auth0ManagementProvider("tenant.example", "id", "secret")
    ticket = await provider.create_email_verification_ticket(SUB, result_url=f"{CANONICAL}/login")
    assert ticket == auth0["answer"]["ticket"]
    ((method, path, body),) = auth0["asked"]
    assert (method, path) == ("POST", "/api/v2/tickets/email-verification")
    assert httpx.Response(200, content=body).json() == {"user_id": SUB, "result_url": f"{CANONICAL}/login", "ttl_sec": 86400}

  async def test_an_answer_without_a_ticket_is_an_error(self, auth0: dict[str, Any]) -> None:
    auth0["answer"] = {}
    with pytest.raises(IdentityError, match="Error creating the email verification link"):
      await Auth0ManagementProvider("tenant.example", "id", "secret").create_email_verification_ticket(SUB, result_url=CANONICAL)
