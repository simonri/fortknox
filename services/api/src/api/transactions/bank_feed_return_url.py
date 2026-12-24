"""Where the person comes back after signing a bank consent on the bank's own page (port of
src/lib/bank-feed/return-url.ts, ported early by banking.api.10; the browser's half is
apps/web/src/lib/bank-feed/return-url.ts).

The redirect method hands the bank the entry point the person started from, on the app origin, with the connection
named. The bank sends the browser back to it with `state` (the same connection id), `result` (ok or error) and `code`
added. The URL carries only the connection id and a result flag: the truth comes from polling the authorisation."""

from typing import Any, Literal
from urllib.parse import quote, urlencode

type BankConnectReturnSurface = Literal["connections", "banking", "onboarding"]
type BankConnectReturnTarget = Literal["connections", "banking", "onboarding", "koppla"]

BANK_CONNECT_RETURN_PARAM = "bank_connect"
"""The query parameter that names the connection on the return (and on the second signatory's reminder link)."""

BANK_CONNECT_RETURN_SURFACES: tuple[str, ...] = ("connections", "banking", "onboarding")
"""The entry points of Koppla banken, each its own page to come back to."""

# An allowlist, so a body can never name another target.
_SURFACE_PATHS = {"connections": "/settings/connections", "banking": "/settings/banking", "onboarding": "/onboarding/books?station=bank"}

BANK_CONNECT_SIGNATORY_TARGET = "koppla"
"""The signatory page: built from the link's token and reachable only from the token routes, never from a session body
(the session routes accept the allowlist above alone)."""


def is_bank_connect_return_surface(value: Any) -> bool:
  return isinstance(value, str) and value in BANK_CONNECT_RETURN_SURFACES


def bank_connect_return_url(origin: str, surface: str, connection_id: str, *, token: str | None = None) -> str:
  """bankConnectReturnUrl: the target's page on `origin` with the connection named; the signatory page needs the
  link's token."""
  if surface == BANK_CONNECT_SIGNATORY_TARGET:
    if not token:
      raise ValueError("The signatory return needs the link token")
    path = f"/koppla/{quote(token, safe="!'()*~")}"
  else:
    path = _SURFACE_PATHS[surface]
  return f"{origin.rstrip('/')}{path}{'&' if '?' in path else '?'}{urlencode({BANK_CONNECT_RETURN_PARAM: connection_id})}"
