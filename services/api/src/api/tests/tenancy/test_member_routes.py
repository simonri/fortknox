"""Ports of src/app/api/company/members/invite/__tests__/route.test.ts (30),
src/app/api/company/members/invite/[id]/__tests__/route.test.ts (23), src/app/api/company/members/__tests__/route.test.ts
(5) and src/app/api/company/members/[id]/__tests__/route.test.ts (19), at the f55bc8614 pin (tenancy.delta.01).

The routes run against the migrated database. As in Accounted's tests, the invite token, the multi-user state, the
mail service, the brand sender, the invite templates and the brand lookup behind the trusted-origin resolver are
replaced; the resolver itself is real.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.auth import service as auth_service
from api.common.route_context import request_user
from api.companies import members_endpoints, trusted_origin
from api.companies.branding import BrandLookup
from api.companies.entitlements import MultiUserAccess
from api.mailer import send_invite
from api.mailer.brand_sender import BrandSender
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar
from api.tests.platform.mail_fakes import make_brand
from api.tests.tenancy.conftest import make_company, new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


@dataclass
class Mail:
  configured: bool = True
  result: SendEmailResult = field(default_factory=lambda: SendEmailResult(success=True, message_id="msg-1"))
  sent: list[SendEmailOptions] = field(default_factory=list)
  html_data: list[Any] = field(default_factory=list)
  sender: BrandSender = field(default_factory=lambda: BrandSender(from_name=None, from_address=None, reply_to=None, brand=None))
  base_url: str = "http://localhost:3000"
  multi_user: MultiUserAccess = field(default_factory=lambda: MultiUserAccess("entitled"))
  # Hosts the brand lookup knows; None = the lookup fails.
  brand_hosts: set[str] | None = field(default_factory=lambda: {"portal.brand.test"})
  token: tuple[str, str] = ("tok-plain", "tok-hash")
  expiry: datetime = datetime(2026, 8, 1, tzinfo=UTC)
  email_exists: bool | Exception = False
  provision_calls: list[tuple[str, str]] = field(default_factory=list)
  provision_error: auth_service.ProvisionError | None = None


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mail:
  fake = Mail()

  class Service:
    def is_configured(self) -> bool:
      return fake.configured

    async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
      fake.sent.append(options)
      return fake.result

  async def sender_for_company(company_id: Any) -> BrandSender:
    return fake.sender

  def html(data: Any) -> str:
    fake.html_data.append(data)
    return f"<p>{data.invite_url}</p>"

  async def lookup(host: str, *, session: Any = None) -> BrandLookup:
    if fake.brand_hosts is None:
      return BrandLookup(None, True)
    return BrandLookup(make_brand(domain=host) if host in fake.brand_hosts else None, False)

  async def multi_user_state(session: AsyncSession, company_id: Any) -> MultiUserAccess:
    return fake.multi_user

  async def check_email_exists(session: AsyncSession, email: str) -> bool:
    if isinstance(fake.email_exists, Exception):
      raise fake.email_exists
    return fake.email_exists

  async def provision(email: str, redirect_to: str) -> auth_service.ProvisionError | None:
    fake.provision_calls.append((email, redirect_to))
    return fake.provision_error

  monkeypatch.setattr(send_invite, "get_email_service", lambda: Service())
  monkeypatch.setattr(send_invite, "get_sender_for_company", sender_for_company)
  monkeypatch.setattr(send_invite, "get_base_url_for_brand", lambda brand: fake.base_url)
  monkeypatch.setattr(send_invite, "generate_invite_email_subject", lambda data: "subject")
  monkeypatch.setattr(send_invite, "generate_invite_email_html", html)
  monkeypatch.setattr(send_invite, "generate_invite_email_text", lambda data: "text")
  monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", lookup)
  monkeypatch.setattr(members_endpoints.entitlements, "get_multi_user_state", multi_user_state)
  monkeypatch.setattr(members_endpoints.mail_service, "check_email_exists", check_email_exists)
  monkeypatch.setattr(auth_service, "generate_invite_token", lambda: fake.token)
  monkeypatch.setattr(auth_service, "get_invite_expiry", lambda: fake.expiry)
  monkeypatch.setattr(auth_service, "provision_invited_user", provision)
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.accounted.test")
  monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "")
  return fake


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def invitations(session: AsyncSession, company_id: UUID) -> list[Any]:
  return (
    await session.execute(
      text("SELECT id, email, role, status, token_hash, invited_by, expires_at FROM company_invitations WHERE company_id = :c ORDER BY created_at"),
      {"c": company_id},
    )
  ).all()


def invite(client: httpx.AsyncClient, body: dict[str, Any], url: str = "/company/members/invite") -> Any:
  return client.post(url, json=body)


BRAND_URL = "https://portal.brand.test/company/members/invite"


class TestInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mail: Mail) -> None:
    response = await anonymous(app, "POST", "/company/members/invite", json={"email": "x@y.se"})
    assert response.status_code == 401

  async def test_refuses_non_admin_members_with_403(self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail) -> None:
    await make_company(session, user, role="member")
    response = await invite(client, {"email": "x@y.se"})
    assert response.status_code == 403
    assert response.json() == {"error": "Behörighet saknas."}

  async def test_blocks_invites_with_403_and_upsell_when_multi_user_is_frozen(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.multi_user = MultiUserAccess("frozen")
    response = await invite(client, {"email": "x@y.se"})
    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "Bjud in fler personer med betald plan."
    assert body["capability_blocked"] is True
    assert body["capability"] == "multi_user"
    assert mail.sent == []

  async def test_still_allows_invites_during_the_post_lapse_grace_window(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.multi_user = MultiUserAccess("grace", "2099-01-01T00:00:00.000Z")
    response = await invite(client, {"email": "x@y.se"})
    assert response.status_code == 200

  async def test_rejects_an_invalid_email_with_400(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    assert (await invite(client, {"email": "not-an-email"})).status_code == 400

  async def test_rejects_an_unknown_role_with_400(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    assert (await invite(client, {"email": "x@y.se", "role": "superuser"})).status_code == 400

  async def test_creates_the_invitation_and_reports_email_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    response = await invite(client, {"email": "Client@Example.com", "role": "viewer"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["email"] == "client@example.com"
    assert data["email_sent"] is True
    assert [m.to for m in mail.sent] == ["client@example.com"]
    # The accept link is always returned.
    assert data["inviteUrl"] == "https://app.accounted.test/invite/tok-plain"
    rows = await invitations(session, company)
    assert [(r.email, r.role, r.status, r.token_hash, r.invited_by) for r in rows] == [("client@example.com", "viewer", "pending", "tok-hash", user.id)]

  async def test_sends_the_branded_invite(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.sender = BrandSender(
      from_name="Siffra", from_address="noreply@post.siffra.se", reply_to="support@siffra.se", brand=make_brand(app_name="Siffra", domain="app.siffra.se")
    )
    mail.base_url = "https://app.siffra.se"
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert mail.html_data[0].invite_url == "https://app.siffra.se/invite/tok-plain"
    assert mail.html_data[0].app_name == "Siffra"
    assert response.json()["data"]["inviteUrl"] == "https://app.siffra.se/invite/tok-plain"
    sent = mail.sent[0]
    assert (sent.from_name, sent.from_address, sent.reply_to) == ("Siffra", "noreply@post.siffra.se", "support@siffra.se")

  async def test_keeps_the_canonical_link_and_platform_sender_for_an_unbranded_company(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert mail.html_data[0].invite_url == "https://app.accounted.test/invite/tok-plain"
    assert mail.html_data[0].app_name is None
    sent = mail.sent[0]
    assert (sent.from_name, sent.from_address, sent.reply_to) == (None, None, None)

  async def test_reports_email_sent_false_when_the_send_fails(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.result = SendEmailResult(success=False, error="smtp down")
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "pending"
    assert data["email_sent"] is False
    assert data["inviteUrl"] == "https://app.accounted.test/invite/tok-plain"

  async def test_no_mail_provider_configured_invite_created_link_returned_warn_logged(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.configured = False
    with capture_logs() as logs:
      response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "pending"
    assert data["email_sent"] is False
    assert data["user_provisioned"] is False
    assert data["inviteUrl"] == "https://app.accounted.test/invite/tok-plain"
    assert mail.sent == []
    warned = " ".join(str(entry) for entry in logs if entry.get("log_level") == "warning")
    assert "email service not configured" in warned
    # The raw token never reaches the log.
    assert "tok-plain" not in warned

  async def test_503s_when_the_brand_lookup_fails_instead_of_mailing_a_canonical_link(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.brand_hosts = None
    response = await invite(client, {"email": "client@example.com"}, BRAND_URL)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TRANSIENT_ERROR"
    assert mail.sent == []

  async def test_uses_a_registered_brand_request_host_in_the_invitation_email(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    response = await invite(client, {"email": "client@example.com"}, BRAND_URL)
    assert response.status_code == 200
    assert mail.html_data[0].invite_url == "https://portal.brand.test/invite/tok-plain"

  async def test_falls_back_to_the_canonical_app_for_an_untrusted_spoofed_request_host(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    response = await invite(client, {"email": "client@example.com"}, "https://portal.brand.test.attacker.test/company/members/invite")
    assert response.status_code == 200
    assert mail.html_data[0].invite_url == "https://app.accounted.test/invite/tok-plain"

  # ── AUTH_SIGNUPS_DISABLED provisioning ──

  async def test_leaves_behavior_unchanged_when_the_flag_is_unset(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    mail.email_exists = RuntimeError("must not be asked")
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert response.json()["data"]["email_sent"] is True
    assert response.json()["data"]["user_provisioned"] is False
    assert mail.provision_calls == []

  async def test_flag_on_and_account_exists_skips_provisioning(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    mail.email_exists = True
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert mail.provision_calls == []
    assert response.json()["data"]["email_sent"] is True
    assert response.json()["data"]["user_provisioned"] is False

  async def test_flag_on_and_no_account_provisions_with_the_invite_redirect(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    response = await invite(client, {"email": "Client@Example.com"})
    assert response.status_code == 200
    assert len(mail.provision_calls) == 1
    email, redirect = mail.provision_calls[0]
    assert email == "client@example.com"
    assert "/invite/tok-plain" in redirect
    assert response.json()["data"]["user_provisioned"] is True
    assert response.json()["data"]["email_sent"] is True

  async def test_uses_a_registered_brand_request_host_for_the_provisioning_redirect(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    response = await invite(client, {"email": "client@example.com"}, BRAND_URL)
    assert response.status_code == 200
    assert mail.provision_calls == [("client@example.com", "https://portal.brand.test/invite/tok-plain")]

  async def test_flag_on_and_provisioning_fails_surfaces_a_swedish_error_and_logs_a_masked_address(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    mail.provision_error = auth_service.ProvisionError(code="unexpected_failure", message="Error sending invite email")
    with capture_logs() as logs:
      response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 502
    assert "SMTP" in response.json()["error"]
    assert mail.sent == []
    assert await invitations(session, company) == []
    logged = " ".join(str(entry) for entry in logs if entry.get("log_level") == "error")
    assert "c***@example.com" in logged
    assert "client@example.com" not in logged

  async def test_flag_on_and_existence_check_errors_warns_and_provisions_anyway(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    mail.email_exists = RuntimeError("Could not find the function public.check_email_exists(email_to_check)")
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert len(mail.provision_calls) == 1
    assert response.json()["data"]["user_provisioned"] is True
    assert response.json()["data"]["email_sent"] is True

  async def test_flag_on_and_the_email_already_registered_is_treated_as_an_existing_account(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    mail.provision_error = auth_service.ProvisionError(code="email_exists", message="A user with this email address has already been registered")
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert response.json()["data"]["user_provisioned"] is False
    assert response.json()["data"]["email_sent"] is True

  async def test_flag_on_no_account_no_mail_provider_link_still_returned(
    self, client: httpx.AsyncClient, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AUTH_SIGNUPS_DISABLED", "true")
    mail.configured = False
    response = await invite(client, {"email": "client@example.com"})
    assert response.status_code == 200
    assert mail.provision_calls == [("client@example.com", "https://app.accounted.test/invite/tok-plain")]
    data = response.json()["data"]
    assert data["user_provisioned"] is True
    assert data["email_sent"] is False
    assert mail.sent == []
    assert data["inviteUrl"] == "https://app.accounted.test/invite/tok-plain"


# ── /company/members/invite/{id} ─────────────────────────────────────────────────────────────────────────────


async def pending_invite(session: AsyncSession, company_id: UUID, user: User, *, status: str = "pending") -> UUID:
  invite_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO company_invitations (id, company_id, email, role, token_hash, invited_by, status, expires_at)
      VALUES (:id, :c, 'client@example.com', 'viewer', 'hash-old', :u, :s, '2026-09-22T10:00:00Z')
    """),
    {"id": invite_id, "c": company_id, "u": user.id, "s": status},
  )
  return invite_id


async def invite_row(session: AsyncSession, invite_id: UUID) -> Any:
  return (await session.execute(text("SELECT status, token_hash, invited_by, expires_at FROM company_invitations WHERE id = :id"), {"id": invite_id})).one()


@pytest.fixture
def fresh_token(mail: Mail) -> Mail:
  mail.token = ("gnubok_inv_fresh", "hash-fresh")
  mail.expiry = datetime(2026, 10, 9, 10, 0, tzinfo=UTC)
  return mail


class TestResendInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mail: Mail) -> None:
    response = await anonymous(app, "POST", f"/company/members/invite/{uuid4()}")
    assert response.status_code == 401
    assert mail.sent == []

  async def test_returns_403_for_a_caller_who_is_not_owner_or_admin_before_looking_up_the_invite(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail
  ) -> None:
    company_id = await make_company(session, user, role="member")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json() == {"error": "Behörighet saknas."}
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert mail.sent == []

  async def test_returns_404_when_the_invitation_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    other = await make_company(session, user, active=False)
    invite_id = await pending_invite(session, other, user)
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 404
    assert response.json() == {"error": "Inbjudan hittades inte."}
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert mail.sent == []

  async def test_returns_409_when_the_invitation_is_no_longer_pending(self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail) -> None:
    company_id = await make_company(session, user, role="admin")
    invite_id = await pending_invite(session, company_id, user, status="accepted")
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 409
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert mail.sent == []

  async def test_refuses_with_the_seat_gate_envelope_when_multi_user_is_frozen(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    mail.multi_user = MultiUserAccess("frozen")
    invite_id = await pending_invite(session, company, user)
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json()["capability_blocked"] is True
    assert response.json()["capability"] == "multi_user"
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert mail.sent == []

  async def test_revives_an_expired_invitation_rotates_the_token_extends_the_expiry_resends_the_mail(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fresh_token: Mail
  ) -> None:
    invite_id = await pending_invite(session, company, user)
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 200
    assert response.json()["data"] == {
      "id": str(invite_id),
      "email": "client@example.com",
      "role": "viewer",
      "status": "pending",
      "expires_at": "2026-10-09T10:00:00.000Z",
      "email_sent": True,
      "inviteUrl": "https://app.accounted.test/invite/gnubok_inv_fresh",
    }
    row = await invite_row(session, invite_id)
    assert (row.token_hash, row.invited_by, row.expires_at) == ("hash-fresh", user.id, datetime(2026, 10, 9, 10, 0, tzinfo=UTC))
    assert [m.to for m in fresh_token.sent] == ["client@example.com"]
    data = fresh_token.html_data[0]
    assert (data.company_name, data.inviter_email, data.invite_url) == ("Acme AB", "test@example.com", "https://app.accounted.test/invite/gnubok_inv_fresh")

  async def test_keeps_the_renewed_invitation_and_returns_the_link_when_the_mail_send_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, fresh_token: Mail
  ) -> None:
    fresh_token.result = SendEmailResult(success=False, error="smtp down")
    company_id = await make_company(session, user, role="admin")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 200
    assert response.json()["data"]["email_sent"] is False
    assert response.json()["data"]["inviteUrl"] == "https://app.accounted.test/invite/gnubok_inv_fresh"

  async def test_returns_500_and_sends_nothing_when_the_token_update_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fresh_token: Mail
  ) -> None:
    invite_id = await pending_invite(session, company, user)
    await session.execute(text("CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
    await session.execute(text("CREATE TRIGGER refuse BEFORE UPDATE ON company_invitations FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))
    response = await client.post(f"/company/members/invite/{invite_id}")
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte skicka om inbjudan."}
    assert fresh_token.sent == []

  async def test_503s_before_rotating_the_token_when_the_brand_lookup_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, fresh_token: Mail
  ) -> None:
    fresh_token.brand_hosts = None
    invite_id = await pending_invite(session, company, user)
    response = await client.post(f"https://portal.brand.test/company/members/invite/{invite_id}")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TRANSIENT_ERROR"
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert fresh_token.sent == []


class TestRevokeInvite:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "DELETE", f"/company/members/invite/{uuid4()}")
    assert response.status_code == 401

  async def test_returns_403_for_a_caller_who_is_not_owner_or_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, write_guards: Any
  ) -> None:
    # Accounted used a viewer behind a mocked write gate; the real gate refuses a viewer earlier, so a member (past
    # the write gate, short of owner/admin) reaches the route's own role check.
    company_id = await make_company(session, user, role="member")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.delete(f"/company/members/invite/{invite_id}")
    assert response.status_code == 403
    assert response.json() == {"error": "Behörighet saknas."}
    assert (await invite_row(session, invite_id)).status == "pending"

  async def test_returns_404_when_the_invitation_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    other = await make_company(session, user, active=False)
    invite_id = await pending_invite(session, other, user)
    response = await client.delete(f"/company/members/invite/{invite_id}")
    assert response.status_code == 404

  async def test_returns_400_when_the_invitation_is_no_longer_pending(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    invite_id = await pending_invite(session, company, user, status="revoked")
    response = await client.delete(f"/company/members/invite/{invite_id}")
    assert response.status_code == 400
    assert response.json() == {"error": "Inbjudan är inte väntande."}

  async def test_revokes_a_pending_invitation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, role="admin")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.delete(f"/company/members/invite/{invite_id}")
    assert response.status_code == 200
    assert response.json() == {"data": {"revoked": str(invite_id)}}
    row = await invite_row(session, invite_id)
    assert (row.status, row.token_hash) == ("revoked", "hash-old")


class TestUpdateInviteRole:
  """PATCH /company/members/invite/{id} (f55bc8614): change the role a pending invitation grants."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, mail: Mail) -> None:
    response = await anonymous(app, "PATCH", f"/company/members/invite/{uuid4()}", json={"role": "member"})
    assert response.status_code == 401

  async def test_returns_400_for_a_role_an_invitation_cannot_grant_owner_included(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    invite_id = await pending_invite(session, company, user)
    for body in ({"role": "owner"}, {"role": "boss"}, {}):
      assert (await client.patch(f"/company/members/invite/{invite_id}", json=body)).status_code == 400
    assert (await invite_role(session, invite_id)) == "viewer"

  async def test_returns_403_for_a_caller_who_is_not_owner_or_admin_before_looking_up_the_invite(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail
  ) -> None:
    company_id = await make_company(session, user, role="member")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "admin"})
    assert response.status_code == 403
    assert response.json() == {"error": "Behörighet saknas."}
    assert (await invite_role(session, invite_id)) == "viewer"

  async def test_returns_404_when_the_invitation_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    other = await make_company(session, user, active=False)
    invite_id = await pending_invite(session, other, user)
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "member"})
    assert response.status_code == 404
    assert (await invite_role(session, invite_id)) == "viewer"

  async def test_answers_404_for_a_path_id_that_is_not_a_uuid_before_any_read(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    response = await client.patch("/company/members/invite/inv-1", json={"role": "member"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"

  async def test_returns_409_when_the_invitation_is_no_longer_pending(self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail) -> None:
    company_id = await make_company(session, user, role="admin")
    invite_id = await pending_invite(session, company_id, user, status="accepted")
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "member"})
    assert response.status_code == 409
    assert (await invite_role(session, invite_id)) == "viewer"

  async def test_returns_409_when_the_invitation_stopped_being_pending_before_the_write(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invite_id = await pending_invite(session, company, user)
    real = members_endpoints._load_invite_for_management

    async def accepted_meanwhile(ctx: Any, invite: str) -> Any:
      loaded = await real(ctx, invite)
      await session.execute(text("UPDATE company_invitations SET status = 'accepted' WHERE id = :id"), {"id": invite_id})
      return loaded

    monkeypatch.setattr(members_endpoints, "_load_invite_for_management", accepted_meanwhile)
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "member"})
    assert response.status_code == 409
    assert response.json() == {"error": "Inbjudan är inte längre aktiv."}
    assert (await invite_role(session, invite_id)) == "viewer"

  async def test_changes_the_role_of_a_pending_invitation_conditional_on_it_still_being_pending(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail
  ) -> None:
    company_id = await make_company(session, user, role="admin")
    invite_id = await pending_invite(session, company_id, user)
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "admin"})
    assert response.status_code == 200
    assert response.json() == {"data": {"id": str(invite_id), "email": "client@example.com", "role": "admin", "status": "pending"}}
    assert (await invite_role(session, invite_id)) == "admin"
    # A role change rotates no token and mails nothing.
    assert (await invite_row(session, invite_id)).token_hash == "hash-old"
    assert mail.sent == []

  async def test_writes_nothing_when_the_role_is_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    invite_id = await pending_invite(session, company, user)
    before = await scalar(session, "SELECT xmin::text FROM company_invitations WHERE id = :id", id=invite_id)
    response = await client.patch(f"/company/members/invite/{invite_id}", json={"role": "viewer"})
    assert response.status_code == 200
    assert await scalar(session, "SELECT xmin::text FROM company_invitations WHERE id = :id", id=invite_id) == before


async def invite_role(session: AsyncSession, invite_id: UUID) -> str:
  return await scalar(session, "SELECT role FROM company_invitations WHERE id = :id", id=invite_id)


# ── POST /company/members/invite: re-inviting and the byrå's profile pick (f55bc8614) ─────────────────────────


async def existing_invite(session: AsyncSession, company_id: UUID, user: User, expires_at: datetime) -> UUID:
  invite_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO company_invitations (id, company_id, email, role, token_hash, invited_by, status, expires_at)
      VALUES (:id, :c, 'client@example.com', 'viewer', 'hash-old', :u, 'pending', :x)
    """),
    {"id": invite_id, "c": company_id, "u": user.id, "x": expires_at},
  )
  return invite_id


class TestReinvite:
  async def test_refuses_a_second_send_with_409_while_the_pending_invitation_is_still_valid(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    await existing_invite(session, company, user, datetime.now(UTC) + timedelta(hours=1))
    response = await invite(client, {"email": "client@example.com", "role": "viewer"})
    assert response.status_code == 409
    assert response.json() == {"error": "En inbjudan har redan skickats till denna e-post."}
    assert mail.sent == []

  async def test_re_issues_a_pending_invitation_whose_link_has_expired_instead_of_answering_409(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    invite_id = await existing_invite(session, company, user, datetime.now(UTC) - timedelta(hours=1))
    response = await invite(client, {"email": "client@example.com", "role": "viewer"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["email_sent"] is True
    assert data["inviteUrl"] == "https://app.accounted.test/invite/tok-plain"
    assert [m.to for m in mail.sent] == ["client@example.com"]
    # The invitation is updated in place with a fresh link.
    rows = await invitations(session, company)
    assert [(r.id, r.token_hash, r.status) for r in rows] == [(invite_id, "tok-hash", "pending")]


@pytest_asyncio.fixture
async def client_company(session: AsyncSession, user: User) -> UUID:
  """A client company of the caller's byrå team (the caller is the byrå: an admin there)."""
  team = await new_team(session, user, kind="byra", role="admin")
  company_id = await make_company(session, user, name="Klient AB", role="admin", team_id=team)
  await session.execute(
    text("UPDATE companies SET suggested_profile_id = 'limited-company-no-employees', suggested_profile_version = 1 WHERE id = :c"), {"c": company_id}
  )
  return company_id


async def company_profile(session: AsyncSession, company_id: UUID) -> tuple[Any, Any]:
  row = (await session.execute(text("SELECT profile_id, profile_version FROM companies WHERE id = :c"), {"c": company_id})).one()
  return (row.profile_id, row.profile_version)


class TestInviteClientProfile:
  """POST /company/members/invite: the byrå picks the client profile."""

  async def test_requires_a_profile_from_the_byra_of_a_client_company(
    self, client: httpx.AsyncClient, session: AsyncSession, client_company: UUID, mail: Mail
  ) -> None:
    response = await invite(client, {"email": "kund@example.com"})
    assert response.status_code == 400
    assert response.json() == {"error": "Välj vilken profil kunden ska starta med."}
    assert await company_profile(session, client_company) == (None, None)
    assert mail.sent == []

  async def test_stores_the_picked_profile_on_the_client_company_before_inviting(
    self, client: httpx.AsyncClient, session: AsyncSession, client_company: UUID, mail: Mail
  ) -> None:
    response = await invite(client, {"email": "kund@example.com", "profile_id": "limited-company-with-employees"})
    assert response.status_code == 200
    assert await company_profile(session, client_company) == ("limited-company-with-employees", 1)
    assert [m.to for m in mail.sent] == ["kund@example.com"]

  async def test_writes_nothing_when_the_pick_is_the_profile_the_company_already_has(
    self, client: httpx.AsyncClient, session: AsyncSession, client_company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(text("UPDATE companies SET profile_id = 'retail', profile_version = 1 WHERE id = :c"), {"c": client_company})
    stored: list[Any] = []

    async def store(*args: Any) -> None:
      stored.append(args)

    monkeypatch.setattr(members_endpoints.client_profile, "store_client_profile", store)
    response = await invite(client, {"email": "kund@example.com", "profile_id": "retail"})
    assert response.status_code == 200
    assert stored == []

  async def test_creates_no_invitation_when_the_profile_cannot_be_stored(
    self, client: httpx.AsyncClient, session: AsyncSession, client_company: UUID, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(*args: Any) -> Exception:
      return RuntimeError("boom")

    monkeypatch.setattr(members_endpoints.client_profile, "store_client_profile", failing)
    response = await invite(client, {"email": "kund@example.com", "profile_id": "association"})
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte spara kundens profil."}
    assert await invitations(session, client_company) == []
    assert mail.sent == []

  async def test_refuses_a_profile_from_anyone_who_is_not_the_clients_byra(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, mail: Mail
  ) -> None:
    response = await invite(client, {"email": "kollega@example.com", "profile_id": "sole-trader"})
    assert response.status_code == 403
    assert response.json() == {"error": "Bara kundens byrå kan välja profil."}
    assert await company_profile(session, company) == (None, None)

  async def test_refuses_a_profile_id_that_does_not_exist(self, client: httpx.AsyncClient, client_company: UUID, mail: Mail) -> None:
    response = await invite(client, {"email": "kund@example.com", "profile_id": "freelancer"})
    assert response.status_code == 400


# ── GET /company/members (f55bc8614) ──────────────────────────────────────────────────────────────────────────


async def set_profile(session: AsyncSession, user_id: UUID, email: str, full_name: str | None) -> None:
  await session.execute(
    text("""
      INSERT INTO profiles (id, email, full_name) VALUES (:u, :e, :n)
      ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, full_name = EXCLUDED.full_name
    """),
    {"u": user_id, "e": email, "n": full_name},
  )


class TestListMembers:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/company/members")).status_code == 401

  async def test_returns_the_profile_choice_to_the_byra_of_a_client_company(self, client: httpx.AsyncClient, client_company: UUID, mail: Mail) -> None:
    response = await client.get("/company/members")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["canInvite"] is True
    assert data["profileChoice"] == {"current": None, "preselected": "limited-company-no-employees"}

  async def test_returns_no_profile_choice_to_a_company_that_is_not_a_byra_client(self, client: httpx.AsyncClient, company: UUID, mail: Mail) -> None:
    response = await client.get("/company/members")
    assert response.status_code == 200
    assert response.json()["data"]["profileChoice"] is None

  async def test_never_asks_for_the_choice_when_the_caller_cannot_invite(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team = await new_team(session, user, kind="byra", role="admin")
    await make_company(session, user, name="Klient AB", role="member", team_id=team)
    asked: list[Any] = []

    async def spy(*args: Any) -> None:
      asked.append(args)

    monkeypatch.setattr(members_endpoints.client_profile, "read_client_profile_choice", spy)
    data = (await client.get("/company/members")).json()["data"]
    assert data["canInvite"] is False
    assert data["profileChoice"] is None
    assert asked == []

  async def test_returns_each_members_name_for_the_attribution_lines_null_without_one(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, mail: Mail
  ) -> None:
    other = await insert_user(session)
    await insert_company_member(session, company, other, "member")
    await set_profile(session, user.id, "jonas@example.com", " Jonas Ek ")
    await set_profile(session, other, "anna@example.com", None)
    members = (await client.get("/company/members")).json()["data"]["members"]
    assert sorted((m["user_id"], m["email"], m["full_name"]) for m in members) == sorted(
      [(str(user.id), "jonas@example.com", "Jonas Ek"), (str(other), "anna@example.com", None)]
    )


# ── /company/members/{id} (f55bc8614) ─────────────────────────────────────────────────────────────────────────


async def add_member(session: AsyncSession, company_id: UUID, *, role: str = "member", source: str = "direct") -> tuple[UUID, UUID]:
  """Another user in the company: (member row id, user id)."""
  other = await insert_user(session)
  member_id = uuid4()
  await session.execute(
    text("INSERT INTO company_members (id, company_id, user_id, role, source) VALUES (:id, :c, :u, :r, :s)"),
    {"id": member_id, "c": company_id, "u": other, "r": role, "s": source},
  )
  return member_id, other


async def member_role(session: AsyncSession, member_id: UUID) -> str | None:
  return await scalar(session, "SELECT role FROM company_members WHERE id = :id", id=member_id)


class TestUpdateMemberRole:
  """PATCH /company/members/{id}: owner only, never the caller's own row, the owner's row or a team-sourced row."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "PATCH", f"/company/members/{uuid4()}", json={"role": "viewer"})
    assert response.status_code == 401

  async def test_returns_400_for_a_role_outside_the_grantable_ones_owner_included(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    member_id, _ = await add_member(session, company)
    for body in ({"role": "owner"}, {"role": "superuser"}, {"role": ""}, {}):
      assert (await client.patch(f"/company/members/{member_id}", json=body)).status_code == 400
    assert await member_role(session, member_id) == "member"

  @pytest.mark.parametrize("caller_role", ["admin", "member", "viewer", "invoicer"])
  async def test_returns_403_for_a_caller_who_is_not_the_owner_admin_included_before_looking_up_the_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, caller_role: str
  ) -> None:
    company_id = await make_company(session, user, role=caller_role)
    member_id, _ = await add_member(session, company_id)
    response = await client.patch(f"/company/members/{member_id}", json={"role": "viewer"})
    assert response.status_code == 403
    if caller_role in ("admin", "member"):
      # Past the write gate: the route's own owner check refuses.
      assert response.json() == {"error": "Behörighet saknas."}
    assert await member_role(session, member_id) == "member"

  async def test_returns_404_when_the_member_is_not_in_the_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    other_company = await make_company(session, user, active=False)
    member_id, _ = await add_member(session, other_company)
    response = await client.patch(f"/company/members/{member_id}", json={"role": "viewer"})
    assert response.status_code == 404
    assert response.json() == {"error": "Medlem hittades inte."}
    assert await member_role(session, member_id) == "member"

  async def test_answers_404_for_a_path_id_that_is_not_a_uuid_before_any_read(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.patch("/company/members/new", json={"role": "viewer"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"

  async def test_refuses_the_callers_own_role(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    own = await scalar(session, "SELECT id FROM company_members WHERE company_id = :c AND user_id = :u", c=company, u=user.id)
    response = await client.patch(f"/company/members/{own}", json={"role": "member"})
    assert response.status_code == 400
    assert response.json() == {"error": "Du kan inte ändra din egen roll."}
    assert await member_role(session, own) == "owner"

  async def test_refuses_the_owners_role_for_an_owner_caller_too(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company, role="owner")
    response = await client.patch(f"/company/members/{member_id}", json={"role": "admin"})
    assert response.status_code == 400
    assert response.json() == {"error": "Ägarens roll kan inte ändras här."}
    assert await member_role(session, member_id) == "owner"

  async def test_refuses_a_team_sourced_member_its_role_follows_the_team(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company, role="admin", source="team")
    response = await client.patch(f"/company/members/{member_id}", json={"role": "member"})
    assert response.status_code == 400
    assert "teamet" in response.json()["error"]
    assert await member_role(session, member_id) == "admin"

  async def test_refuses_demoting_the_last_owner_or_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The count of owners and admins reads 1, as Accounted's mock answered it. With an owner caller the database
    # always holds two (the caller and the admin), so the count is narrowed to the admin being demoted.
    member_id, _ = await add_member(session, company, role="admin")
    monkeypatch.setattr(members_endpoints, "COMPANY_ADMIN_ROLES", ("admin",))
    response = await client.patch(f"/company/members/{member_id}", json={"role": "viewer"})
    assert response.status_code == 409
    assert response.json() == {"error": "Företaget måste ha minst en ägare eller administratör."}
    assert await member_role(session, member_id) == "admin"

  async def test_fails_closed_500_when_the_owner_and_admin_count_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    member_id, _ = await add_member(session, company, role="admin")
    real_text = members_endpoints.text

    def broken(sql: str) -> Any:
      return real_text(sql.replace("role IN :roles", "role IN :roles AND 1/0 = 1") if "count(*)" in sql else sql)

    monkeypatch.setattr(members_endpoints, "text", broken)
    response = await client.patch(f"/company/members/{member_id}", json={"role": "viewer"})
    assert response.status_code == 500
    assert await member_role(session, member_id) == "admin"

  async def test_demotes_an_admin_while_another_owner_or_admin_remains(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company, role="admin")
    response = await client.patch(f"/company/members/{member_id}", json={"role": "member"})
    assert response.status_code == 200
    assert response.json()["data"]["role"] == "member"
    assert await member_role(session, member_id) == "member"

  async def test_changes_a_member_to_the_invoicing_role_scoped_to_the_member_and_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    member_id, other = await add_member(session, company)
    # The same user in another company keeps its role there.
    elsewhere = await make_company(session, user, active=False)
    await insert_company_member(session, elsewhere, other, "member")
    response = await client.patch(f"/company/members/{member_id}", json={"role": "invoicer"})
    assert response.status_code == 200
    assert response.json() == {"data": {"id": str(member_id), "user_id": str(other), "role": "invoicer"}}
    assert await member_role(session, member_id) == "invoicer"
    assert await scalar(session, "SELECT role FROM company_members WHERE company_id = :c AND user_id = :u", c=elsewhere, u=other) == "member"

  async def test_lets_the_owner_promote_a_member_to_admin(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company)
    response = await client.patch(f"/company/members/{member_id}", json={"role": "admin"})
    assert response.status_code == 200
    assert await member_role(session, member_id) == "admin"

  async def test_writes_nothing_when_the_role_is_unchanged(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company)
    before = await scalar(session, "SELECT xmin::text FROM company_members WHERE id = :id", id=member_id)
    response = await client.patch(f"/company/members/{member_id}", json={"role": "member"})
    assert response.status_code == 200
    assert await scalar(session, "SELECT xmin::text FROM company_members WHERE id = :id", id=member_id) == before

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company)
    await session.execute(text("CREATE FUNCTION pg_temp.refuse_role() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
    await session.execute(text("CREATE TRIGGER refuse_role BEFORE UPDATE ON company_members FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_role()"))
    response = await client.patch(f"/company/members/{member_id}", json={"role": "viewer"})
    assert response.status_code == 500
    assert response.json() == {"error": "Kunde inte ändra rollen."}


class TestRemoveMember:
  """DELETE /company/members/{id} through the shared gate."""

  async def test_returns_403_for_a_caller_who_is_not_owner_or_admin(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, role="member")
    member_id, _ = await add_member(session, company_id)
    response = await client.delete(f"/company/members/{member_id}")
    assert response.status_code == 403
    assert await member_role(session, member_id) == "member"

  async def test_removes_a_direct_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, role="admin")
    member_id, _ = await add_member(session, company_id)
    response = await client.delete(f"/company/members/{member_id}")
    assert response.status_code == 200
    assert response.json() == {"data": {"removed": str(member_id)}}
    assert await member_role(session, member_id) is None

  async def test_still_refuses_the_owner(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    member_id, _ = await add_member(session, company, role="owner")
    response = await client.delete(f"/company/members/{member_id}")
    assert response.status_code == 400
    assert await member_role(session, member_id) == "owner"
