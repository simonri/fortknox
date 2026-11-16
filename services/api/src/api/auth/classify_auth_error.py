"""Auth error kinds (port of src/lib/auth/classify-auth-error.ts).

Classifies an identity-provider error into the few kinds the auth pages map to localized inline messages. The codes
are GoTrue's; the Auth0 adapter (api.auth.identity) reports its errors under the same codes, so the pages keep one
vocabulary. Unknown email and wrong password share `invalid_credentials` (anti-enumeration).
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

type AuthErrorKind = Literal[
  "invalid_credentials",
  "email_not_confirmed",
  "rate_limited",
  "user_banned",
  "email_exists",
  "weak_password",
  "email_invalid",
  "signup_disabled",
  "unknown",
]

CODE_MAP: dict[str, AuthErrorKind] = {
  "invalid_credentials": "invalid_credentials",
  "email_not_confirmed": "email_not_confirmed",
  "over_request_rate_limit": "rate_limited",
  "over_email_send_rate_limit": "rate_limited",
  "user_banned": "user_banned",
  "user_already_exists": "email_exists",
  "email_exists": "email_exists",
  "weak_password": "weak_password",
  "email_address_invalid": "email_invalid",
  "signup_disabled": "signup_disabled",
  "email_provider_disabled": "signup_disabled",
}


def _field(error: object, name: str) -> Any:
  if isinstance(error, Mapping):
    return error.get(name)
  return getattr(error, name, None)


def classify_auth_error(error: object) -> AuthErrorKind:
  if error is None or isinstance(error, str | int | float | bool):
    return "unknown"
  code, message, status = _field(error, "code"), _field(error, "message"), _field(error, "status")

  if isinstance(code, str) and code in CODE_MAP:
    return CODE_MAP[code]

  if isinstance(message, str):
    if re.search(r"invalid login credentials", message, re.I):
      return "invalid_credentials"
    if re.search(r"email not confirmed", message, re.I):
      return "email_not_confirmed"
    if re.search(r"already registered", message, re.I):
      return "email_exists"
    if re.search(r"signups? not allowed", message, re.I):
      return "signup_disabled"
    if re.search(r"signups? (are )?disabled", message, re.I):
      return "signup_disabled"
    if re.search(r"rate limit", message, re.I):
      return "rate_limited"

  if status == 429:
    return "rate_limited"

  return "unknown"
