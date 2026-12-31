"""A verified BankID login becomes an Auth0 session (PLAN 4.4), where Accounted minted a GoTrue magic link for the browser.

The API signs a short-lived assertion naming the account; Auth0 (an Action, or a connection in front of it) trusts it and signs the person
in. Which of PLAN 4.4's two paths Auth0 takes is on the switch-on checklist (PLAN 9), so this side is the adapter and a fake."""

import time
from typing import Final, Protocol
from uuid import uuid4

from jose import jwt

from api.auth.identity import IdentityUser
from api.settings import settings

ASSERTION_LIFETIME_SECONDS: Final = 60


class BankIdSessionExchange(Protocol):
  async def mint(self, user: IdentityUser) -> str:
    """The one-time token the browser hands Auth0 to be signed in as `user`. Raises when none can be made."""
    ...


class SignedAssertionExchange:
  """A JWT (HS256) with the account's sub, valid for a minute. `jti` lets the Action refuse a second use, as a magic link was single-use."""

  def __init__(self, secret: str) -> None:
    self._secret = secret

  async def mint(self, user: IdentityUser) -> str:
    now = int(time.time())
    claims = {
      "iss": settings.API_BASE_URL,
      "aud": f"https://{settings.AUTH0_DOMAIN}/",
      "sub": user.sub,
      "email": user.email,
      "amr": ["bankid"],
      "jti": uuid4().hex,
      "iat": now,
      "exp": now + ASSERTION_LIFETIME_SECONDS,
    }
    return jwt.encode(claims, self._secret, algorithm="HS256")


class FakeSessionExchange:
  """Development and tests: a token nothing accepts, and the accounts one was minted for."""

  def __init__(self) -> None:
    self.minted: list[str] = []

  async def mint(self, user: IdentityUser) -> str:
    self.minted.append(user.sub)
    return f"fake-bankid-login-{uuid4().hex}"


def bankid_session_exchange() -> BankIdSessionExchange:
  if settings.BANKID_LOGIN_ASSERTION_SECRET:
    return SignedAssertionExchange(settings.BANKID_LOGIN_ASSERTION_SECRET)
  if settings.is_development() or settings.is_testing():
    return FakeSessionExchange()
  raise RuntimeError("FORTKNOX_BANKID_LOGIN_ASSERTION_SECRET is required for BankID login outside development")
