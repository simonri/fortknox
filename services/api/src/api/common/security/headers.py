"""The edge's response headers (port of Accounted's next.config.ts `poweredByHeader` and `headers()`).

Accounted served these from Next.js. Fortknox's web app is static files behind Traefik (apps/web Dockerfile,
docker-compose.prod.yml), so this module is the header contract itself: the rules in Next's shape (a path-to-regexp
`source` and its headers, in order), for whatever serves the edge to apply. Wiring it into the edge is web_shell's
(FOLLOWUPS).

Next applies every matching rule, so the catch-all leaves out the embeddable document routes (the inline preview and
the PDF a signer reads): its X-Frame-Options DENY would clash with their SAMEORIGIN, and Chromium blocks a response with duplicate X-Frame-Options or
CSP values ("Det här innehållet har blockerats"). The Content-Security-Policy goes only where the proxy does not set
its per-request nonce policy (STATIC_POLICY_SOURCE, api.common.security.csp); a path the proxy stamps must never
carry a second one, or the browser enforces both.
"""

from typing import TypedDict

from api.common.security.csp import STATIC_POLICY_SOURCE, build_content_security_policy, csp_origins_from_env
from api.settings import Environment, settings

POWERED_BY_HEADER = False
"""No `X-Powered-By`: it only tells a scanner which framework (and which set of known issues) to try."""

CATCH_ALL_SOURCE = "/((?!api/documents/[^/]+/inline$|api/signera/[^/]+/document$|api/signing/me/[^/]+/document$).*)"
INLINE_DOCUMENT_SOURCE = "/api/documents/:id/inline"
SIGNING_DOCUMENT_SOURCES = ("/api/signera/:token/document", "/api/signing/me/:signerId/document")
"""The PDF a signer reads, embedded on /signera/:token and in the app's signing step (<object> on the signing page)."""
EMBEDDABLE_DOCUMENT_SOURCES = (INLINE_DOCUMENT_SOURCE, *SIGNING_DOCUMENT_SOURCES)


class Header(TypedDict):
  key: str
  value: str


class HeaderRule(TypedDict):
  source: str
  headers: list[Header]


def _security_headers(frame_options: str) -> list[Header]:
  return [
    {"key": "Strict-Transport-Security", "value": "max-age=63072000; includeSubDomains; preload"},
    {"key": "X-Frame-Options", "value": frame_options},
    {"key": "X-Content-Type-Options", "value": "nosniff"},
    {"key": "Referrer-Policy", "value": "strict-origin-when-cross-origin"},
    {"key": "Permissions-Policy", "value": "camera=(), microphone=(), geolocation=(), payment=()"},
  ]


def static_content_security_policy() -> str:
  """The CSP of every response the proxy does not stamp with its nonce policy: static assets, the /rl analytics
  rewrite, .well-known, the storage proxy. Built from the settings (Accounted: the public env at build time)."""
  return build_content_security_policy(origins=csp_origins_from_env(), is_dev=settings.ENV == Environment.development)


def header_rules() -> list[HeaderRule]:
  """next.config.ts `headers()`, in its order."""
  return [
    {"source": CATCH_ALL_SOURCE, "headers": _security_headers("DENY")},
    {"source": STATIC_POLICY_SOURCE, "headers": [{"key": "Content-Security-Policy", "value": static_content_security_policy()}]},
    # The document inline preview must be embeddable in same-origin iframes (the verifikat preview Sheet), and so must
    # the PDF a signer reads (the signing page's <object>). Their CSP is only `frame-ancestors 'self'`: `object-src
    # 'none'` (or `default-src 'none'`) would break Chrome's built-in PDF viewer, which renders inline PDFs through an
    # internal <embed> (crbug.com/271452). nosniff and the route's explicit Content-Type already prevent MIME confusion.
    *(
      HeaderRule(
        source=source,
        headers=[*_security_headers("SAMEORIGIN"), {"key": "Content-Security-Policy", "value": "frame-ancestors 'self'"}],
      )
      for source in EMBEDDABLE_DOCUMENT_SOURCES
    ),
  ]
