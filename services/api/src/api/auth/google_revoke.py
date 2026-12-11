"""Revoking a Google OAuth grant, for every integration that holds one (mail, cloud backup) (port of
src/lib/auth/google-revoke.ts)."""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.fetch_with_timeout import OAUTH_REVOKE_TIMEOUT_MS
from api.common.js_error import error_name

REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"

# What Google answered when asked to revoke a grant.
#   revoked          Google confirmed it (200).
#   already_invalid  Google no longer knows the token (400 invalid_token): the person removed the app at
#                    myaccount.google.com, or the grant was revoked or expired before. Nothing is left.
#   failed           no confirmation: a timeout, a network error, any other answer.
type GoogleRevocationOutcome = Literal["revoked", "already_invalid", "failed"]


@dataclass(frozen=True, slots=True)
class GoogleRevocationResult:
  outcome: GoogleRevocationOutcome
  # HTTP status, or None when no answer arrived.
  status: int | None
  # Google's error code or the local error's name. Never the token.
  error: str | None


async def revoke_google_token(token: str) -> GoogleRevocationResult:
  """Revoke a grant at Google, so deleting our copy of a token is not the only thing that ends the access.

  Revoking a refresh token also revokes the access tokens issued from it, and the app leaves the account's list of
  third-party access, so this ends the app's access to that Google account rather than to one token. Callers that may
  hold the same account under several connections check that first (the mail integration's revokeStoredGrant).

  The token goes in a form-encoded body, never in the URL. Best effort by contract: it never raises, so a slow or
  broken Google can never block the deletion that follows it."""
  try:
    response = await fetch_module.fetch(
      REVOKE_ENDPOINT,
      {
        "method": "POST",
        "signal": AbortSignal.timeout(OAUTH_REVOKE_TIMEOUT_MS),
        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        "body": urlencode({"token": token}),
      },
    )
    if response.is_success:
      return GoogleRevocationResult("revoked", response.status_code, None)
    try:
      await response.aread()
      body = response.json()
    except Exception:
      body = {}
    raw = body.get("error") if isinstance(body, dict) else None
    error = raw[:64] if isinstance(raw, str) else None
    outcome: GoogleRevocationOutcome = "already_invalid" if response.status_code == 400 and error == "invalid_token" else "failed"
    return GoogleRevocationResult(outcome, response.status_code, error)
  except Exception as err:
    # A TimeoutError or a network failure. The name only: nothing that could echo the request body into a log line.
    return GoogleRevocationResult("failed", None, error_name(err))
