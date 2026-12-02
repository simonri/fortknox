from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from api.common.schemas import Schema


class UserInfo(Schema):
  sub: str
  email: str | None = None
  # Whether Auth0 vouches for the address (the namespaced email_verified claim the post-login Action adds); None when
  # the token does not carry it.
  email_verified: bool | None = None
  name: str | None = None
  picture: str | None = None
  # The verified token's snapshot of the account's server-side flags (Auth0 app_metadata, added to the access token
  # by the post-login Action): has_password, bankid_linked, bankid_pending, mfa_exempt_until. Like Accounted's JWT
  # app_metadata it can be one token lifetime stale.
  app_metadata: dict[str, Any] = Field(default_factory=dict)
  # 'aal2' when the session passed a second factor (amr contains "mfa"), else 'aal1'; None when unknown.
  aal: str | None = None
  # The Auth0 session the token belongs to (session timeouts key on it), and when the user authenticated.
  session_id: str | None = None
  auth_time: int | None = None
  # Whether the account has a verified (confirmed) MFA factor, put in the access token by the post-login Action from
  # event.user.enrolledFactors (PLAN 4.4: the step-up is decided from the token). None when the token lacks it.
  has_verified_factor: bool | None = None


class MeResponse(Schema):
  id: UUID
  email: str | None = None
  timezone: str | None = None


class MeUpdate(Schema):
  timezone: str = Field(max_length=64, description="IANA timezone name, e.g. 'Europe/Stockholm'.")

  @field_validator("timezone")
  @classmethod
  def _known_timezone(cls, value: str) -> str:
    try:
      ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
      raise ValueError(f"Unknown timezone: {value}") from e
    return value
