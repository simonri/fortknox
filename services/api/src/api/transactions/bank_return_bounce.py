"""A bank's redirect return through the canonical origin (src/lib/connect/return-bounce.ts, mcp.api.08's file, ported
ahead whole by banking.api.10: core may not import api.mcp, and GET /bank/return checks the target).

Connect accepts one return origin per connector key: the canonical app origin. A person on another origin Fortknox
serves, such as a white-label brand host, signs there and must come back there, where their session lives. So the return
Connect is given is a hop on the canonical origin naming the real target, and GET /bank/return forwards the browser to
it with the bank's parameters (state, result, code), once the target is a trusted app origin and a signing page."""

from urllib.parse import urlencode

from api.common.whatwg_url import url_href, url_origin

RETURN_BOUNCE_PATH = "/bank/return"
"""The hop on the canonical origin (Accounted's /api/bank/return; PLAN 1 decision 4 drops /api, and like the Enable
Banking callback the app origin forwards it to the API)."""

RETURN_BOUNCE_TARGET_PARAM = "to"
"""The query parameter that names the real return on the hop."""

# The pages a bank's return may land on: the Koppla banken entry points and Betalningar.
_BOUNCE_TARGET_PATHS = ("/settings/connections", "/settings/banking", "/onboarding/books", "/payments")
# The signatory pages, one token segment each: /koppla/<token> (bank consent) and /betala/<token> (payments).
_BOUNCE_TARGET_TOKEN_PREFIXES = ("/koppla/", "/betala/")


def is_return_bounce_target(pathname: str) -> bool:
  """isReturnBounceTarget: an allowlist, so the hop can only ever finish a signing."""
  if pathname in _BOUNCE_TARGET_PATHS:
    return True
  return any(pathname.startswith(p) and len(pathname) > len(p) and "/" not in pathname[len(p) :] for p in _BOUNCE_TARGET_TOKEN_PREFIXES)


def via_canonical_origin(target: str, canonical_origin: str) -> str:
  """viaCanonicalOrigin: `target` as Connect may take it: unchanged on the canonical origin, else the hop that
  forwards to it."""
  href = url_href(target)
  canonical = url_origin(canonical_origin)
  if href is None or canonical is None:
    raise ValueError("Invalid URL")
  if url_origin(href) == canonical:
    return href
  return f"{canonical}{RETURN_BOUNCE_PATH}?{urlencode({RETURN_BOUNCE_TARGET_PARAM: href})}"
