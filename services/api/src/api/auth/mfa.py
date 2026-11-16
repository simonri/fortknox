"""MFA policy (port of src/lib/auth/mfa.ts, ported early by auth.api.01).

On hosted, anyone with a verified factor is stepped up to AAL2; forcing enrolment on users without one is what
FORTKNOX_REQUIRE_MFA controls. Self-hosted deployments have no MFA gates. Enforcement is application-side (the
request guards), never in the database.

`user` is anything with an `app_metadata` mapping: Accounted read GoTrue's app_metadata, Fortknox reads the Auth0
app_metadata the post-login Action puts in the access token (api.auth.claims).
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from api.auth.dates import js_date_parse
from api.common.public_flags import flag_enabled, is_self_hosted


class HasAppMetadata(Protocol):
  @property
  def app_metadata(self) -> Mapping[str, Any] | None: ...


def _meta(user: HasAppMetadata | Mapping[str, Any]) -> Mapping[str, Any]:
  if isinstance(user, Mapping):
    meta = user.get("app_metadata")
  else:
    meta = user.app_metadata
  return meta if isinstance(meta, Mapping) else {}


def is_mfa_required() -> bool:
  from api.settings import settings

  if is_self_hosted():
    return False
  return flag_enabled(settings.REQUIRE_MFA)


def is_mfa_exemption_active(user: HasAppMetadata | Mapping[str, Any], now: datetime | None = None) -> bool:
  """A time-boxed operator exemption: `app_metadata.mfa_exempt_until` holds an ISO timestamp, and the gate is skipped
  only while that instant is in the future. Anything malformed enforces MFA."""
  until = _meta(user).get("mfa_exempt_until")
  if not isinstance(until, str):
    return False
  expires = js_date_parse(until)
  if expires is None:
    return False
  current = now or datetime.now(UTC)
  return expires > current.timestamp() * 1000


def is_mfa_exempt(user: HasAppMetadata | Mapping[str, Any]) -> bool:
  """BankID-linked users (BankID is inherently 2FA) and a live exemption stand outside every MFA gate."""
  if _meta(user).get("bankid_linked"):
    return True
  return is_mfa_exemption_active(user)


def mfa_step_up_applies(user: HasAppMetadata | Mapping[str, Any]) -> bool:
  """Whether a session below AAL2 must be stepped up, given that the user has a verified factor to step up with.
  Independent of FORTKNOX_REQUIRE_MFA on purpose: someone who enrolled an authenticator asked for it."""
  if is_self_hosted():
    return False
  return not is_mfa_exempt(user)


def should_enforce_mfa(user: HasAppMetadata | Mapping[str, Any]) -> bool:
  """Whether a user WITHOUT a verified factor must enrol one: hosted with FORTKNOX_REQUIRE_MFA on, and not exempt."""
  if not is_mfa_required():
    return False
  return not is_mfa_exempt(user)
