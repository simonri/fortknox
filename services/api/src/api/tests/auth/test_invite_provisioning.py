"""api.auth.service.provision_invited_user: GoTrue's auth.admin.inviteUserByEmail on Auth0 (no TS counterpart: the
TS called GoTrue, whose own behavior these cases pin; the member route's use of it is tenancy's
tests/tenancy/test_member_routes.py). DECISIONS 2026-11-16 auth gate."""

from urllib.parse import parse_qs, urlsplit

import pytest
from api.auth import service as auth_service
from api.auth.identity import IdentityError, InMemoryIdentityProvider
from api.mailer.service import SendEmailResult
from api.tests.auth.mail_doubles import Mailer
from api.tests.auth.tenancy_doubles import CANONICAL, Tenancy

pytestmark = pytest.mark.asyncio

INVITE = f"{CANONICAL}/invite/gnubok_inv_abc"


def link_of(mailer: Mailer) -> dict[str, list[str]]:
  [mail] = mailer.sent
  url = next(word for word in mail.text.split() if word.startswith(f"{CANONICAL}/auth/callback?"))
  return parse_qs(urlsplit(url).query)


async def test_creates_an_unverified_account_and_mails_the_invite_link(idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer) -> None:
  assert await auth_service.provision_invited_user("ny@example.com", INVITE) is None

  [account] = [u for u in idp.users.values() if u.email == "ny@example.com"]
  assert account.email_verified is False
  assert account.password  # a random password nobody knows
  [(sub, args)] = idp.calls_to("create_password_reset_ticket")
  assert sub == account.sub
  assert args == {"result_url": INVITE}

  [mail] = mailer.sent
  assert mail.to == "ny@example.com"
  assert mail.subject == "Du har blivit inbjuden"
  query = link_of(mailer)
  assert query["type"] == ["invite"]
  assert query["next"] == ["/invite/gnubok_inv_abc"]
  assert query["token_hash"][0].startswith("ticket-")


async def test_answers_email_exists_for_an_address_with_an_account(idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer) -> None:
  idp.add_user("auth0|old", "finns@example.com")
  error = await auth_service.provision_invited_user("finns@example.com", INVITE)
  assert error is not None
  assert error.code == "email_exists"
  assert mailer.sent == []


async def test_removes_the_account_and_answers_gotrues_error_when_the_mail_fails(idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer) -> None:
  mailer.result = SendEmailResult(success=False, error="smtp down")
  error = await auth_service.provision_invited_user("ny@example.com", INVITE)
  assert error == auth_service.ProvisionError(code="unexpected_failure", message="Error sending invite email")
  assert [u for u in idp.users.values() if u.email == "ny@example.com"] == []


async def test_removes_the_account_when_the_ticket_cannot_be_created(idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer) -> None:
  idp.fail["create_password_reset_ticket"] = IdentityError("down", code="unexpected_failure", status=500)
  error = await auth_service.provision_invited_user("ny@example.com", INVITE)
  assert error is not None and error.code == "unexpected_failure"
  assert idp.calls_to("delete_user") != []
  assert mailer.sent == []


async def test_lands_an_untrusted_redirect_on_the_canonical_login(idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer) -> None:
  assert await auth_service.provision_invited_user("ny@example.com", "https://evil.example/invite/x") is None
  [(_, args)] = idp.calls_to("create_password_reset_ticket")
  assert args == {"result_url": f"{CANONICAL}/login"}
  assert "next" not in link_of(mailer)
