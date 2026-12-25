"""SkatteverketAuthError (src/extensions/general/skatteverket/lib/api-client.ts), in a module of its own because the token
store raises it and the client imports the token store."""

from dataclasses import dataclass
from typing import Literal

type SkvAuthErrorCode = Literal[
  # No tokens stored; the user needs to run the BankID flow.
  "NOT_CONNECTED",
  # 401 from Skatteverket; refresh exhausted or token rejected.
  "SESSION_EXPIRED",
  # The refresh count hit its cap (10) before the user logged in again.
  "REFRESH_EXHAUSTED",
  # 401 with "Token has been revoked.": the local row is cleared, the user must reconnect.
  "TOKEN_REVOKED",
  # 403 with "Behörighet": the user is not authorized for this company at Skatteverket.
  "BEHORIGHET_SAKNAS",
  # 403 invalid_scope: the stored token predates a scope the service requires. Never the gateway's contract error (#1155).
  "MISSING_SCOPE",
  # A generic 403, and the gateway's contract error.
  "ACCESS_DENIED",
  "RATE_LIMITED",
  # The stored tokens cannot be decrypted (key rotated or row tampered with).
  "TOKEN_CORRUPTED",
  # The system credentials could not be minted, were rejected or lack scope: run-level, fixed in configuration.
  "SYSTEM_AUTH_FAILED",
  # 403 on a system-mode call: this company has not granted, or has revoked, the behörighet. Company-level.
  "OMBUD_GRANT_MISSING",
]


@dataclass(frozen=True, slots=True)
class StoredTokenVersion:
  """Which stored token a verdict was reached on. Every store makes a new row, so the row's id names one stored token;
  refresh_count is kept beside it."""

  row_id: str
  refresh_count: int


@dataclass(frozen=True, slots=True)
class TokenRow:
  user_id: str
  version: StoredTokenVersion | None = None


class SkatteverketAuthError(Exception):
  """An auth, access or throttle refusal; `code` picks the caller's branch. `detail` APIGW_CLIENT_REFUSED narrows it to the
  gateway refusing the APIGW client itself, an installation-level state no connection can change. `token_row` is the
  stored personal token a user-mode verdict is about: a caller flags that row only while it is still that token."""

  name = "SkatteverketAuthError"

  def __init__(self, message: str, code: SkvAuthErrorCode, detail: Literal["APIGW_CLIENT_REFUSED"] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code: SkvAuthErrorCode = code
    self.detail = detail
    self.token_row: TokenRow | None = None


def is_apigw_client_refusal(err: object) -> bool:
  """True when `err` is Skatteverket's gateway refusing the APIGW client itself."""
  return isinstance(err, SkatteverketAuthError) and err.detail == "APIGW_CLIENT_REFUSED"
