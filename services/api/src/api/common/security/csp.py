"""Content Security Policy (port of lib/security/csp.ts).

One builder, two variants, so every directive except script-src is written once:

- Nonce policy (a nonce is passed): a fresh nonce per request; script-src trusts it plus 'strict-dynamic' and
  nothing inline without it. A route that renders its own HTML page with inline scripts takes the forwarded nonce
  (`request_csp_nonce`).
- Static policy (no nonce): for responses that run no inline script at all.

style-src keeps 'unsafe-inline' on purpose: React style attributes and component libraries' inline styles need it,
and a nonce in style-src would make browsers ignore 'unsafe-inline' for style attributes as well.

The directives are Accounted's, byte for byte (the tests pin them), including its Supabase and Enable Banking
sources. Which origins Fortknox fills in is `csp_origins_from_env` (see its docstring).
"""

import base64
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

from api.common.js_regex import js_re
from api.settings import settings

CSP_NONCE_HEADER = "x-nonce"
"""Request header that carries the per-request nonce from the edge proxy to the routes that render HTML."""

PROXY_MATCHER_EXCLUSIONS = "|".join(
  [
    "_next/static",
    "_next/image",
    "favicon.ico",
    "\\.well-known",
    "rl/",
    "sw\\.js",
    "sw-register\\.js",
    "manifest\\.json",
    "manifest\\.webmanifest",
    "robots\\.txt$",
    "sitemap\\.xml$",
    "icons/",
    ".*\\.(?:svg|png|jpg|jpeg|gif|webp|ico|js|json)$",
  ]
)
"""The paths Accounted's proxy matcher excluded, as the body of its negative lookahead (kept for the edge port).
robots.txt and sitemap.xml are crawler files that never read a session; anchored, so only the exact files skip the
proxy."""

_DOCUMENT_ROUTE = js_re(r"^\/api\/(?:storage(?:\/|$)|documents\/[^/]+\/inline$|signera\/[^/]+\/document$|signing\/me\/[^/]+\/document$)")

STATIC_POLICY_SOURCE = f"/((?={PROXY_MATCHER_EXCLUSIONS}|api/storage(?:/|$)).*)"
"""The headers() `source` of every path that carries the static policy: all paths the proxy never sees, plus the
storage proxy route. The embeddable document routes (inline preview, signing PDF) have their own rule and match
neither."""


def proxy_owns_content_security_policy(pathname: str) -> bool:
  """Whether the proxy sets the nonce policy on this path's response. The stored-document routes answer with a
  policy of their own (OPAQUE_DOCUMENT_CSP for active content, `frame-ancestors 'self'` on the inline preview and on
  the PDF a signer reads, so the page can embed it), never the app's page policy (frame-ancestors 'none')."""
  return _DOCUMENT_ROUTE.search(pathname) is None


@dataclass(frozen=True, slots=True)
class CspOrigins:
  supabase_url: str
  """The browser's data API origin (Accounted: the Supabase API origin), or ''."""
  supabase_ws_url: str
  """Its WebSocket origin (wss/ws), or ''."""
  turnstile: bool
  """Whether Cloudflare Turnstile may load its script and frame."""


TURNSTILE_ORIGIN = "https://challenges.cloudflare.com"

_HTTP_SCHEME = js_re(r"^http(s?):")


def csp_origins_from_env(env: Mapping[str, str | None] | None = None) -> CspOrigins:
  """The origins the policy allows. Accounted read NEXT_PUBLIC_SUPABASE_URL, NEXT_PUBLIC_SUPABASE_WS_URL (else the
  URL with http(s) made ws(s)) and NEXT_PUBLIC_TURNSTILE_SITE_KEY. Fortknox's browser talks to this API instead of
  Supabase, so the data origin is FORTKNOX_API_BASE_URL, with FORTKNOX_CSP_WS_URL as the explicit WebSocket
  override and FORTKNOX_TURNSTILE_SITE_KEY for Turnstile; `env` (those names) replaces the settings in tests."""
  if env is None:
    env = {
      "FORTKNOX_API_BASE_URL": settings.API_BASE_URL,
      "FORTKNOX_CSP_WS_URL": settings.CSP_WS_URL,
      "FORTKNOX_TURNSTILE_SITE_KEY": settings.TURNSTILE_SITE_KEY,
    }
  api_url = env.get("FORTKNOX_API_BASE_URL") or ""
  ws_url = env.get("FORTKNOX_CSP_WS_URL")
  return CspOrigins(
    supabase_url=api_url,
    supabase_ws_url=ws_url if ws_url is not None else _HTTP_SCHEME.sub(lambda m: f"ws{m.group(1)}:", api_url, count=1),
    turnstile=bool(env.get("FORTKNOX_TURNSTILE_SITE_KEY")),
  )


def build_content_security_policy(*, origins: CspOrigins, is_dev: bool, nonce: str | None = None) -> str:
  supabase_url, supabase_ws_url = origins.supabase_url, origins.supabase_ws_url
  turnstile_origin = f" {TURNSTILE_ORIGIN}" if origins.turnstile else ""
  # With 'strict-dynamic' a CSP3 browser ignores 'self' and the host entries for scripts; they stay as the fallback
  # for browsers that predate it. No 'unsafe-inline' in either variant.
  trust = f" 'nonce-{nonce}' 'strict-dynamic'" if nonce else ""
  eval_source = " 'unsafe-eval'" if is_dev else ""
  return "; ".join(
    [
      "default-src 'self'",
      f"connect-src 'self' {supabase_url} {supabase_ws_url} https://*.supabase.co wss://*.supabase.co https://*.enablebanking.com",
      "style-src 'self' 'unsafe-inline' https://*.enablebanking.com",
      f"script-src 'self'{trust}{eval_source} https://*.enablebanking.com{turnstile_origin}",
      "img-src 'self' data: blob: https:",
      "font-src 'self'",
      "worker-src 'self' blob:",
      # object-src allows blob: for Chrome's built-in PDF viewer on blob:-URL invoice previews (crbug.com/271452).
      "object-src 'self' blob:",
      f"frame-src 'self' blob: {supabase_url}{turnstile_origin}",
      "frame-ancestors 'none'",
      # A nonce only protects scripts whose URL the page chose: an injected <base href> would re-point every
      # nonce-carrying relative src at another host.
      "base-uri 'self'",
    ]
  )


def generate_csp_nonce() -> str:
  """A fresh nonce: 128 random bits, base64."""
  return base64.b64encode(secrets.token_bytes(16)).decode("ascii")


_NONCE = js_re(r"^[A-Za-z0-9+/_-]+={0,2}$")
"""The characters Next.js accepts in a nonce source: base64 and base64url, with padding."""


def request_csp_nonce(headers: Mapping[str, str]) -> str:
  """The forwarded nonce when the request came through the proxy, else a fresh one, so the page works whichever CSP
  header reaches the browser."""
  forwarded = headers.get(CSP_NONCE_HEADER)
  return forwarded if forwarded and _NONCE.search(forwarded) else generate_csp_nonce()
