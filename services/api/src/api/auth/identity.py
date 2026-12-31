"""The identity provider seen from the API: Auth0's Management API, or an in-memory provider in development and tests.

Accounted called GoTrue's admin API (service role) for what an account's owner cannot write themselves: setting a
password, flipping app_metadata flags, banning a deleted account, changing the address, unlinking identities, and
asking which MFA factors a user has. Fortknox asks Auth0 the same through one adapter, so every route speaks one
vocabulary and tests swap in `InMemoryIdentityProvider`.

Errors carry GoTrue's codes (`weak_password`, `email_exists`, ...) so classify_auth_error and the Swedish messages
keep working unchanged; the Auth0 adapter maps Auth0's answers onto them.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import uuid4

import httpx
import structlog

log = structlog.get_logger()

type FactorStatus = Literal["verified", "unverified"]


@dataclass(frozen=True, slots=True)
class Factor:
  id: str
  factor_type: str
  status: FactorStatus
  # GoTrue's friendly_name; Auth0's authentication method `name`, when it has one.
  friendly_name: str | None = None


@dataclass(frozen=True, slots=True)
class Identity:
  provider: str
  user_id: str
  email: str | None = None
  # Whether the provider vouches for the address (email identities only).
  email_verified: bool | None = None


@dataclass
class IdentityUser:
  sub: str
  email: str | None
  email_verified: bool = False
  app_metadata: dict[str, Any] = field(default_factory=dict)
  user_metadata: dict[str, Any] = field(default_factory=dict)
  identities: list[Identity] = field(default_factory=list)
  factors: list[Factor] = field(default_factory=list)
  blocked: bool = False
  password: str | None = None
  # When the password was last reset or changed (Auth0's `last_password_reset`, an ISO timestamp); None when it never
  # was. A reset proves the address by another means than a BankID signup's confirmation (callback's reconciliation).
  last_password_reset: str | None = None


class IdentityError(Exception):
  """A refusal from the identity provider, in GoTrue's vocabulary (code, HTTP status, English message)."""

  def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.status = status


class IdentityProvider(Protocol):
  async def get_user(self, sub: str) -> IdentityUser | None: ...

  async def list_factors(self, sub: str) -> list[Factor]: ...

  async def delete_factor(self, sub: str, factor_id: str) -> None:
    """Remove one of the user's MFA factors (GoTrue's mfa.unenroll; Auth0 DELETE
    /users/{id}/authentication-methods/{method}). GoTrue's AAL2 rule for a verified factor is the caller's to apply."""
    ...

  async def update_user(
    self,
    sub: str,
    *,
    password: str | None = None,
    email: str | None = None,
    email_verified: bool | None = None,
    app_metadata: dict[str, Any] | None = None,
    user_metadata: dict[str, Any] | None = None,
    blocked: bool | None = None,
  ) -> None:
    """app_metadata and user_metadata REPLACE the stored maps (GoTrue's updateUserById semantics): read-merge-write
    to keep sibling keys."""
    ...

  async def unlink_identity(self, sub: str, provider: str, user_id: str) -> None: ...

  async def add_email_identity(self, sub: str, email: str, *, verified: bool) -> None:
    """Give the account an email (password) identity for `email`."""
    ...

  async def delete_user(self, sub: str) -> None:
    """Delete the account at the provider: its address, metadata, identities, factors and sessions go with it, and
    the address can sign up again (Accounted's erasure wiped all of these from auth.users)."""
    ...

  async def signup(self, email: str, password: str, *, redirect_to: str) -> SignupOutcome:
    """Create an email+password account that must confirm its address (Auth0 /dbconnections/signup; GoTrue's
    signUp). Status 'duplicate' for an address that already has an account (GoTrue's obfuscated answer, no sub),
    'session' never on Auth0 (a signup is never signed in at once). `redirect_to` is where the confirmation link
    lands; it rides along for the confirmation mail (user_metadata.signup_redirect_to on Auth0)."""
    ...

  async def list_sessions(self, sub: str) -> list[str]:
    """The ids of the user's live sessions at the provider (Auth0 GET /users/{id}/sessions)."""
    ...

  async def revoke_session(self, session_id: str) -> None:
    """End one session and the refresh tokens issued under it (Auth0 POST /sessions/{id}/revoke). A session that is
    already gone counts as ended."""
    ...

  async def find_users_by_email(self, email: str) -> list[IdentityUser]:
    """The accounts whose address is `email` (case-insensitive), for GoTrue's "address already registered" check."""
    ...

  async def create_user(self, email: str) -> IdentityUser:
    """An email+password account for `email` created by the server (GoTrue's admin invite): a random password nobody
    knows, the address unverified until the owner follows a ticket. IdentityError `email_exists` when the address
    already has an account."""
    ...

  async def create_password_reset_ticket(self, sub: str, *, result_url: str, identity: Identity | None = None) -> str:
    """A password-change link for the account's email (password) identity (Auth0's Management API
    POST /tickets/password-change), valid as long as GoTrue's recovery link was (24 hours), marking the address
    verified when used as GoTrue's recovery verify did. `identity` names a linked (secondary) email identity when the
    account's primary one is another provider. `result_url` is where the provider sends the browser after the new
    password is saved. Returns the ticket URL; nothing is mailed (POST /auth/password-reset sends the mail)."""
    ...

  async def create_email_verification_ticket(self, sub: str, *, result_url: str) -> str:
    """A link that marks the account's address verified when followed (Auth0's Management API
    POST /tickets/email-verification), valid as long as GoTrue's magic link was (24 hours). The provider then sends the
    browser to `result_url`. Returns the ticket URL; nothing is mailed."""
    ...


type SignupStatus = Literal["session", "duplicate", "confirmation_sent"]


@dataclass(frozen=True, slots=True)
class SignupOutcome:
  status: SignupStatus
  # The new account's subject; None for a duplicate, which created nothing.
  sub: str | None = None


@dataclass
class InMemoryIdentityProvider:
  """The provider development and tests use: users kept in memory, every call recorded, and failures injectable per
  method (`fail[method] = IdentityError(...)` or any exception)."""

  users: dict[str, IdentityUser] = field(default_factory=dict)
  calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
  fail: dict[str, BaseException] = field(default_factory=dict)
  # Forces signup's answer (e.g. "session" for an auto-confirming provider); None: decided from the stored users.
  signup_status: SignupStatus | None = None
  # Live session ids per subject.
  sessions: dict[str, list[str]] = field(default_factory=dict)

  def add_user(self, sub: str, email: str | None = None, **kwargs: Any) -> IdentityUser:
    user = IdentityUser(sub=sub, email=email, **kwargs)
    if not user.identities and email is not None:
      user.identities = [Identity(provider="email", user_id=sub, email=email)]
    self.users[sub] = user
    return user

  def _check(self, method: str, sub: str, args: dict[str, Any]) -> None:
    self.calls.append((method, sub, args))
    error = self.fail.get(method)
    if error is not None:
      raise error

  async def get_user(self, sub: str) -> IdentityUser | None:
    self._check("get_user", sub, {})
    user = self.users.get(sub)
    return copy.deepcopy(user) if user else None

  async def list_factors(self, sub: str) -> list[Factor]:
    self._check("list_factors", sub, {})
    user = self.users.get(sub)
    return list(user.factors) if user else []

  async def delete_factor(self, sub: str, factor_id: str) -> None:
    self._check("delete_factor", sub, {"factor_id": factor_id})
    user = self.users.get(sub)
    if user is None or not any(f.id == factor_id for f in user.factors):
      raise IdentityError("Factor not found", code="mfa_factor_not_found", status=404)
    user.factors = [f for f in user.factors if f.id != factor_id]

  async def update_user(
    self,
    sub: str,
    *,
    password: str | None = None,
    email: str | None = None,
    email_verified: bool | None = None,
    app_metadata: dict[str, Any] | None = None,
    user_metadata: dict[str, Any] | None = None,
    blocked: bool | None = None,
  ) -> None:
    changes = {
      k: v
      for k, v in {
        "password": password,
        "email": email,
        "email_verified": email_verified,
        "app_metadata": app_metadata,
        "user_metadata": user_metadata,
        "blocked": blocked,
      }.items()
      if v is not None
    }
    self._check("update_user", sub, copy.deepcopy(changes))
    user = self.users.get(sub)
    if user is None:
      raise IdentityError("User not found", code="user_not_found", status=404)
    for key, value in changes.items():
      setattr(user, key, copy.deepcopy(value))

  async def unlink_identity(self, sub: str, provider: str, user_id: str) -> None:
    self._check("unlink_identity", sub, {"provider": provider, "user_id": user_id})
    user = self.users.get(sub)
    if user is not None:
      user.identities = [i for i in user.identities if not (i.provider == provider and i.user_id == user_id)]

  async def add_email_identity(self, sub: str, email: str, *, verified: bool) -> None:
    self._check("add_email_identity", sub, {"email": email, "verified": verified})
    user = self.users.get(sub)
    if user is not None:
      user.identities.append(Identity(provider="email", user_id=sub, email=email, email_verified=verified))

  async def delete_user(self, sub: str) -> None:
    self._check("delete_user", sub, {})
    self.users.pop(sub, None)

  async def signup(self, email: str, password: str, *, redirect_to: str) -> SignupOutcome:
    self._check("signup", email, {"password": password, "redirect_to": redirect_to})
    if self.signup_status == "duplicate":
      return SignupOutcome("duplicate")
    if self.signup_status is None and any(u.email and u.email.lower() == email.lower() for u in self.users.values()):
      return SignupOutcome("duplicate")
    user = self.add_user(new_sub(), email, password=password, user_metadata={"signup_redirect_to": redirect_to})
    return SignupOutcome(self.signup_status or "confirmation_sent", user.sub)

  async def list_sessions(self, sub: str) -> list[str]:
    self._check("list_sessions", sub, {})
    return list(self.sessions.get(sub, []))

  async def revoke_session(self, session_id: str) -> None:
    self._check("revoke_session", session_id, {})
    for ids in self.sessions.values():
      if session_id in ids:
        ids.remove(session_id)

  async def create_password_reset_ticket(self, sub: str, *, result_url: str, identity: Identity | None = None) -> str:
    args: dict[str, Any] = {"result_url": result_url}
    if identity is not None:
      args["identity"] = identity.user_id
    self._check("create_password_reset_ticket", sub, args)
    return f"https://identity.test/lo/reset?ticket=ticket-{uuid4().hex}#"

  async def create_email_verification_ticket(self, sub: str, *, result_url: str) -> str:
    self._check("create_email_verification_ticket", sub, {"result_url": result_url})
    return f"https://identity.test/u/email-verification?ticket=ticket-{uuid4().hex}#"

  async def find_users_by_email(self, email: str) -> list[IdentityUser]:
    self._check("find_users_by_email", email, {})
    return [copy.deepcopy(u) for u in self.users.values() if u.email and u.email.lower() == email.lower()]

  async def create_user(self, email: str) -> IdentityUser:
    self._check("create_user", email, {})
    if any(u.email and u.email.lower() == email.lower() for u in self.users.values()):
      raise IdentityError("The user already exists.", code="email_exists", status=409)
    from api.auth.passwords import generate_auth_password

    return copy.deepcopy(self.add_user(new_sub(), email, password=generate_auth_password()))

  def calls_to(self, method: str) -> list[tuple[str, dict[str, Any]]]:
    return [(sub, args) for name, sub, args in self.calls if name == method]


class Auth0ManagementProvider:
  """Auth0's Management API v2 through a machine-to-machine application (client credentials)."""

  def __init__(self, domain: str, client_id: str, client_secret: str) -> None:
    self._base = f"https://{domain}"
    self._client_id = client_id
    self._client_secret = client_secret
    self._token: str | None = None
    self._token_expires = 0.0

  async def _bearer(self, client: httpx.AsyncClient) -> str:
    if self._token is None or time.monotonic() >= self._token_expires:
      response = await client.post(
        f"{self._base}/oauth/token",
        json={"grant_type": "client_credentials", "client_id": self._client_id, "client_secret": self._client_secret, "audience": f"{self._base}/api/v2/"},
      )
      response.raise_for_status()
      payload = response.json()
      self._token = payload["access_token"]
      self._token_expires = time.monotonic() + max(int(payload.get("expires_in", 3600)) - 60, 60)
    return self._token

  async def _request(self, method: str, path: str, json: Any = None) -> Any:
    async with httpx.AsyncClient(timeout=10.0) as client:
      token = await self._bearer(client)
      response = await client.request(method, f"{self._base}/api/v2{path}", json=json, headers={"Authorization": f"Bearer {token}"})
    if response.status_code == 404:
      return None
    if response.status_code >= 400:
      raise _auth0_error(response)
    return response.json() if response.content else None

  async def get_user(self, sub: str) -> IdentityUser | None:
    data = await self._request("GET", f"/users/{_quote(sub)}")
    if data is None:
      return None
    return _identity_user(data)

  async def list_factors(self, sub: str) -> list[Factor]:
    data = await self._request("GET", f"/users/{_quote(sub)}/authentication-methods") or []
    methods = data.get("authenticators", data) if isinstance(data, dict) else data
    return [
      Factor(
        id=str(m.get("id")),
        factor_type=_factor_type(str(m.get("type"))),
        status="verified" if m.get("confirmed") else "unverified",
        friendly_name=m.get("name") if isinstance(m.get("name"), str) else None,
      )
      for m in methods
      if m.get("type") not in ("password", "email")
    ]

  async def delete_factor(self, sub: str, factor_id: str) -> None:
    async with httpx.AsyncClient(timeout=10.0) as client:
      token = await self._bearer(client)
      response = await client.delete(
        f"{self._base}/api/v2/users/{_quote(sub)}/authentication-methods/{_quote(factor_id)}", headers={"Authorization": f"Bearer {token}"}
      )
    if response.status_code == 404:
      raise IdentityError("Factor not found", code="mfa_factor_not_found", status=404)
    if response.status_code >= 400:
      raise _auth0_error(response)

  async def update_user(
    self,
    sub: str,
    *,
    password: str | None = None,
    email: str | None = None,
    email_verified: bool | None = None,
    app_metadata: dict[str, Any] | None = None,
    user_metadata: dict[str, Any] | None = None,
    blocked: bool | None = None,
  ) -> None:
    body: dict[str, Any] = {}
    if password is not None:
      body["password"] = password
    if email is not None:
      body["email"] = email
    if email_verified is not None:
      body["email_verified"] = email_verified
    if blocked is not None:
      body["blocked"] = blocked
    if app_metadata is not None or user_metadata is not None:
      # Auth0 merges metadata maps; the callers pass the whole map, so a key they dropped is cleared explicitly.
      current = await self.get_user(sub)
      if app_metadata is not None:
        body["app_metadata"] = _replacing(current.app_metadata if current else {}, app_metadata)
      if user_metadata is not None:
        body["user_metadata"] = _replacing(current.user_metadata if current else {}, user_metadata)
    if body:
      await self._request("PATCH", f"/users/{_quote(sub)}", json=body)

  async def add_email_identity(self, sub: str, email: str, *, verified: bool) -> None:
    """A database-connection user for the address, linked into the account as a secondary identity."""
    from api.auth.passwords import generate_auth_password

    created = await self._request(
      "POST",
      "/users",
      json={"connection": "Username-Password-Authentication", "email": email, "email_verified": verified, "password": generate_auth_password()},
    )
    await self._request("POST", f"/users/{_quote(sub)}/identities", json={"provider": "auth0", "user_id": created["user_id"]})

  async def delete_user(self, sub: str) -> None:
    # 204 on success; an already deleted user is a 404, which _request reads as done.
    await self._request("DELETE", f"/users/{_quote(sub)}")

  async def unlink_identity(self, sub: str, provider: str, user_id: str) -> None:
    await self._request("DELETE", f"/users/{_quote(sub)}/identities/{_quote(provider)}/{_quote(user_id)}")

  async def _authentication(self, path: str, body: dict[str, Any]) -> httpx.Response:
    """A call to Auth0's public Authentication API on behalf of the web application (no Management token)."""
    from api.settings import settings

    client_id = settings.AUTH0_CLIENT_IDS[0] if settings.AUTH0_CLIENT_IDS else ""
    async with httpx.AsyncClient(timeout=10.0) as client:
      return await client.post(f"{self._base}{path}", json={"client_id": client_id, "connection": DATABASE_CONNECTION, **body})

  async def signup(self, email: str, password: str, *, redirect_to: str) -> SignupOutcome:
    response = await self._authentication("/dbconnections/signup", {"email": email, "password": password, "user_metadata": {"signup_redirect_to": redirect_to}})
    if response.status_code < 400:
      # The answer names the new database user by its id without the connection prefix (`_id`).
      try:
        created = response.json()
      except ValueError:
        created = {}
      user_id = created.get("_id") if isinstance(created, dict) else None
      return SignupOutcome("confirmation_sent", f"auth0|{user_id}" if user_id else None)
    error = _auth0_signup_error(response)
    if error is None:
      return SignupOutcome("duplicate")
    raise error

  async def list_sessions(self, sub: str) -> list[str]:
    ids: list[str] = []
    cursor: str | None = None
    while True:
      query = "take=100" + (f"&from={_quote(cursor)}" if cursor else "")
      page = await self._request("GET", f"/users/{_quote(sub)}/sessions?{query}") or {}
      ids.extend(str(s["id"]) for s in page.get("sessions", []) if s.get("id"))
      cursor = page.get("next")
      if not cursor:
        return ids

  async def revoke_session(self, session_id: str) -> None:
    # 202 accepted; a session that no longer exists is a 404, which _request reads as done.
    await self._request("POST", f"/sessions/{_quote(session_id)}/revoke")

  async def find_users_by_email(self, email: str) -> list[IdentityUser]:
    from urllib.parse import quote

    data = await self._request("GET", f"/users-by-email?email={quote(email.lower(), safe='')}") or []
    return [_identity_user(d) for d in data]

  async def create_user(self, email: str) -> IdentityUser:
    from api.auth.passwords import generate_auth_password

    # Auth0 answers 409 "The user already exists." for a taken address, which _auth0_error maps to email_exists.
    created = await self._request(
      "POST",
      "/users",
      json={"connection": DATABASE_CONNECTION, "email": email, "email_verified": False, "verify_email": False, "password": generate_auth_password()},
    )
    return _identity_user(created)

  async def create_password_reset_ticket(self, sub: str, *, result_url: str, identity: Identity | None = None) -> str:
    body: dict[str, Any] = {"user_id": sub, "result_url": result_url, "ttl_sec": PASSWORD_RESET_TICKET_TTL_SEC, "mark_email_as_verified": True}
    if identity is not None:
      # A linked database identity (the account's primary identity is another provider): Auth0's `identity` field.
      body["identity"] = {"user_id": identity.user_id, "provider": "auth0"}
    data = await self._request("POST", "/tickets/password-change", json=body)
    if not data or not data.get("ticket"):
      raise IdentityError("Error sending recovery email", code="unexpected_failure", status=500)
    return str(data["ticket"])

  async def create_email_verification_ticket(self, sub: str, *, result_url: str) -> str:
    body = {"user_id": sub, "result_url": result_url, "ttl_sec": EMAIL_VERIFICATION_TICKET_TTL_SEC}
    data = await self._request("POST", "/tickets/email-verification", json=body)
    if not data or not data.get("ticket"):
      raise IdentityError("Error creating the email verification link", code="unexpected_failure", status=500)
    return str(data["ticket"])


# GoTrue's recovery link lifetime (its mailer OTP default, as the email-change links use), and its magic link's.
PASSWORD_RESET_TICKET_TTL_SEC = 24 * 60 * 60
EMAIL_VERIFICATION_TICKET_TTL_SEC = 24 * 60 * 60


def _identity_user(data: dict[str, Any]) -> IdentityUser:
  """An Auth0 Management API user object."""
  return IdentityUser(
    sub=data["user_id"],
    email=data.get("email"),
    email_verified=bool(data.get("email_verified")),
    app_metadata=data.get("app_metadata") or {},
    user_metadata=data.get("user_metadata") or {},
    identities=[
      Identity(provider=_provider(i), user_id=str(i.get("user_id")), email=(i.get("profileData") or {}).get("email")) for i in data.get("identities") or []
    ],
    blocked=bool(data.get("blocked")),
    last_password_reset=data.get("last_password_reset") or None,
  )


# Auth0's database connection, GoTrue's email+password provider.
DATABASE_CONNECTION = "Username-Password-Authentication"


def _auth0_signup_error(response: httpx.Response) -> IdentityError | None:
  """Auth0's /dbconnections/signup refusal in GoTrue's vocabulary, or None for its answer to an address that already
  has an account (code invalid_signup / user_exists), which GoTrue obfuscated as a user without identities."""
  try:
    payload = response.json()
  except ValueError:
    payload = {}
  code = str(payload.get("code") or "")
  if code in ("invalid_signup", "user_exists"):
    return None
  message = str(payload.get("description") or payload.get("message") or response.text or "Signup failed")
  if code in ("invalid_password", "password_strength_error", "password_dictionary_error", "password_no_user_info_error"):
    return IdentityError(message, code="weak_password", status=422)
  if response.status_code == 429 or code == "too_many_attempts":
    return IdentityError(message, code="over_request_rate_limit", status=429)
  if code in ("bad.email", "invalid_email"):
    return IdentityError(message, code="email_address_invalid", status=400)
  return _auth0_error(response)


# Auth0 splits GoTrue's `webauthn` factor type in two; the others (totp, phone, ...) keep their names.
_WEBAUTHN_TYPES = frozenset({"webauthn-roaming", "webauthn-platform"})


def _factor_type(auth0_type: str) -> str:
  return "webauthn" if auth0_type in _WEBAUTHN_TYPES else auth0_type


def _quote(value: str) -> str:
  from urllib.parse import quote

  return quote(value, safe="")


def _provider(identity: dict[str, Any]) -> str:
  # Auth0's database connection is GoTrue's "email" provider; social connections keep their names (google-oauth2).
  provider = str(identity.get("provider") or "")
  return "email" if provider == "auth0" else provider


def _replacing(current: dict[str, Any], wanted: dict[str, Any]) -> dict[str, Any]:
  merged: dict[str, Any] = {key: None for key in current if key not in wanted}
  merged.update(wanted)
  return merged


def _auth0_error(response: httpx.Response) -> IdentityError:
  try:
    payload = response.json()
  except ValueError:
    payload = {}
  message = str(payload.get("message") or response.text or "Auth0 request failed")
  lowered = message.lower()
  code: str | None = None
  if response.status_code == 429:
    code = "over_request_rate_limit"
  elif "passwordstrengtherror" in lowered or "password is too weak" in lowered or "passworddictionaryerror" in lowered:
    code = "weak_password"
  elif "already exists" in lowered:
    code = "email_exists"
  elif "email" in lowered and "invalid" in lowered:
    code = "email_address_invalid"
  return IdentityError(message, code=code, status=response.status_code)


_provider_instance: IdentityProvider | None = None


def identity_provider() -> IdentityProvider:
  """The configured provider: Auth0's Management API when its credentials are set, else (development and tests
  only) a process-wide in-memory provider."""
  global _provider_instance
  if _provider_instance is None:
    from api.settings import settings

    if settings.AUTH0_MGMT_CLIENT_ID and settings.AUTH0_MGMT_CLIENT_SECRET and settings.AUTH0_DOMAIN:
      _provider_instance = Auth0ManagementProvider(settings.AUTH0_DOMAIN, settings.AUTH0_MGMT_CLIENT_ID, settings.AUTH0_MGMT_CLIENT_SECRET)
    elif settings.is_development() or settings.is_testing():
      _provider_instance = InMemoryIdentityProvider()
    else:
      raise RuntimeError("FORTKNOX_AUTH0_MGMT_CLIENT_ID and FORTKNOX_AUTH0_MGMT_CLIENT_SECRET are required outside development")
  return _provider_instance


def set_identity_provider(provider: IdentityProvider | None) -> None:
  """Install a provider (tests), or None to rebuild it from the settings on next use."""
  global _provider_instance
  _provider_instance = provider


def new_sub() -> str:
  return f"auth0|{uuid4().hex}"
