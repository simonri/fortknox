"""A Skatteverket auth failure as the structured error the API and MCP surfaces answer (src/extensions/general/skatteverket/lib/error-map.ts)."""

from dataclasses import dataclass

from api.skatteverket.auth_error import SkvAuthErrorCode


@dataclass(frozen=True, slots=True)
class StructuredSkvError:
  code: str
  http_status: int


_NOT_CONNECTED = StructuredSkvError("SKATTEVERKET_NOT_CONNECTED", 401)
_ACCESS_DENIED = StructuredSkvError("SKATTEVERKET_ACCESS_DENIED", 403)

_STRUCTURED: dict[SkvAuthErrorCode, StructuredSkvError] = {
  # All resolved the same way: reconnect with BankID to mint a fresh token with the right scope.
  "NOT_CONNECTED": _NOT_CONNECTED,
  "SESSION_EXPIRED": _NOT_CONNECTED,
  "REFRESH_EXHAUSTED": _NOT_CONNECTED,
  "TOKEN_REVOKED": _NOT_CONNECTED,
  "TOKEN_CORRUPTED": _NOT_CONNECTED,
  "MISSING_SCOPE": _NOT_CONNECTED,
  # Fixed at Skatteverket's Ombud och behörigheter.
  "BEHORIGHET_SAKNAS": _ACCESS_DENIED,
  "ACCESS_DENIED": _ACCESS_DENIED,
  "OMBUD_GRANT_MISSING": _ACCESS_DENIED,
  "RATE_LIMITED": StructuredSkvError("SKATTEVERKET_RATE_LIMITED", 429),
  # Configuration-side: nothing the end user can remediate.
  "SYSTEM_AUTH_FAILED": StructuredSkvError("SKATTEVERKET_INTERNAL_ERROR", 502),
}


def skv_auth_code_to_structured(code: SkvAuthErrorCode) -> StructuredSkvError:
  """Every auth code is recoverable in the commit sense: the operation is fine, the connection, scope or quota is not, so
  the caller reconnects (or waits) and retries the same operation."""
  return _STRUCTURED[code]
