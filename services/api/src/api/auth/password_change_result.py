"""How POST /account/password answers, for the route and its three callers (Säkerhet, /reset-password,
/account/set-password) (port of src/lib/auth/password-change-result.ts, ported early by auth.delta.01).

A 2xx means the password is saved AND every other session of the user is confirmed ended (CASA 2.2.2). The one
failure that leaves the password saved is PASSWORD_CHANGED_REVOCATION_UNCONFIRMED: the write went through and the
identity provider did not confirm the end of the other sessions. Its envelope carries `details.passwordChanged: true`,
so a caller never asks for the same password again and sends the user to "Logga ut från alla enheter" instead.
"""

from typing import Literal, TypedDict

# Registered in api.common.error_registry, which holds its sentences.
PASSWORD_CHANGED_REVOCATION_UNCONFIRMED = "PASSWORD_CHANGED_REVOCATION_UNCONFIRMED"


class PasswordChangedDetails(TypedDict):
  """`error.details` of that failure."""

  # The new password is the user's password now.
  passwordChanged: Literal[True]
  # The other sessions are not confirmed ended.
  otherSessionsEnded: Literal[False]
  # The session that made the request is still signed in.
  sessionKept: bool


def password_saved_despite_failure(body: object) -> bool:
  """Whether a failed POST /account/password says the password was saved all the same: the form must not be offered
  again for the same password."""
  if not body or not isinstance(body, dict):
    return False
  error = body.get("error")
  if not error or not isinstance(error, dict):
    return False
  if error.get("code") == PASSWORD_CHANGED_REVOCATION_UNCONFIRMED:
    return True
  details = error.get("details")
  return bool(details) and isinstance(details, dict) and details.get("passwordChanged") is True
