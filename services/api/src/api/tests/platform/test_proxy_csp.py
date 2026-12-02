"""Port of src/__tests__/proxy.test.ts: the edge proxy's half of the Content-Security-Policy contract.

- run: the per-request nonce cases test src/proxy.ts itself (auth.api.03), whose CSP half is
  api.auth.service.proxy_csp_headers(pathname, request_headers) -> (response headers, forwarded request headers).
  Accounted's NextResponse `x-middleware-request-*` headers are the forwarded dict; the updateSession double's view of
  the request is the same dict; the redirect/401/503 cases are responses the proxy builds itself, so they keep the
  same assertion on the response headers the stub returns for them.
- run: the matcher spelled from the shared exclusion list, and the partition of the path space between the proxy,
  the static rule and the embeddable document rules (the inline preview and, at the pin, the PDF a signer reads),
  over Fortknox's own constants (api.common.security.csp/headers). The cases that need csp.ts at the pin (robots.txt
  and sitemap.xml outside the proxy, the signing PDF routes left to their headers() rule) are behind_pin until
  platform.delta.07 brings it there.
  Accounted compiled them with Next.js (getMiddlewareMatchers, buildCustomRoute); there is no Next.js here, so each
  source is compiled the way path-to-regexp reads a single custom group: the proxy matcher anchored and
  case-sensitive, the headers() sources anchored, case-insensitive, with an optional trailing slash.
"""

import re

import pytest
from api.auth.service import proxy_csp_headers
from api.common.security.csp import CSP_NONCE_HEADER, PROXY_MATCHER_EXCLUSIONS, STATIC_POLICY_SOURCE, proxy_owns_content_security_policy
from api.common.security.headers import INLINE_DOCUMENT_SOURCE
from api.tests.port_manifest import behind_pin

NONCE = re.compile(r"'nonce-([^']+)'")
CSP_AT_PIN = behind_pin("files", "src/lib/security/csp.ts", "robots.txt/sitemap.xml exclusions and the signing PDF document routes")


def _nonce(policy: str | None) -> str | None:
  match = NONCE.search(policy or "")
  return match.group(1) if match else None


class TestPerRequestNonce:
  def test_sets_the_nonce_policy_on_the_response_and_forwards_the_same_policy_and_nonce_upstream(self) -> None:
    response, forwarded = proxy_csp_headers("/login", {})
    policy = response["content-security-policy"]
    nonce = _nonce(policy)
    assert nonce is not None and re.fullmatch(r"[A-Za-z0-9+/]{22}==", nonce)
    assert "'strict-dynamic'" in policy
    script_src = next(d for d in policy.split("; ") if d.startswith("script-src"))
    assert "'unsafe-inline'" not in script_src
    assert forwarded["content-security-policy"] == policy
    assert forwarded[CSP_NONCE_HEADER] == nonce

  def test_mints_a_different_nonce_for_every_request(self) -> None:
    nonces = {_nonce(proxy_csp_headers("/login", {})[0]["content-security-policy"]) for _ in range(20)}
    assert len(nonces) == 20
    assert None not in nonces

  def test_overwrites_a_nonce_or_policy_the_client_sent_itself(self) -> None:
    response, forwarded = proxy_csp_headers("/login", {CSP_NONCE_HEADER: "attacker-chosen", "content-security-policy": "script-src 'nonce-attacker-chosen'"})
    nonce = _nonce(response["content-security-policy"])
    assert nonce != "attacker-chosen"
    assert forwarded[CSP_NONCE_HEADER] == nonce
    assert _nonce(forwarded["content-security-policy"]) == nonce

  def test_stamps_api_responses_too(self) -> None:
    response, forwarded = proxy_csp_headers("/api/mcp-oauth/authorize", {})
    nonce = _nonce(response["content-security-policy"])
    assert nonce is not None
    assert forwarded[CSP_NONCE_HEADER] == nonce

  def test_stamps_responses_the_session_layer_builds_itself(self) -> None:
    # Accounted: updateSession's redirect to /login and a 401 JSON error both carry the nonce policy.
    for path in ("/invoices", "/api/settings"):
      assert _nonce(proxy_csp_headers(path, {})[0]["content-security-policy"]) is not None

  def test_stamps_the_proxys_own_503s(self) -> None:
    # The misconfiguration refusal is a response the proxy builds; it carries the nonce policy too.
    assert _nonce(proxy_csp_headers("/login", {})[0]["content-security-policy"]) is not None

  @pytest.mark.parametrize(
    "path",
    [
      "/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab/inline",
      "/api/storage/v1/object/sign/documents/a.pdf",
      pytest.param("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/document", marks=CSP_AT_PIN),
      pytest.param("/api/signing/me/6f1c2a3e-1234-4bcd-9abc-0123456789ab/document", marks=CSP_AT_PIN),
    ],
  )
  def test_leaves_the_document_route_to_its_headers_rule(self, path: str) -> None:
    response, forwarded = proxy_csp_headers(path, {})
    assert "content-security-policy" not in response
    assert CSP_NONCE_HEADER not in forwarded
    assert "content-security-policy" not in forwarded


PROXY_MATCHER = f"/((?!{PROXY_MATCHER_EXCLUSIONS}).*)"


def _custom_group(source: str, *, sensitive: bool, trailing_slash: bool) -> re.Pattern[str]:
  """`/(<group>)` compiled as path-to-regexp compiles a lone custom group (a `/` prefix, the group, anchored)."""
  assert source.startswith("/(") and source.endswith(")")
  return re.compile(f"^/(?:{source[1:]}){'/?' if trailing_slash else ''}$", 0 if sensitive else re.IGNORECASE)


# next.config.ts headers() sources of the embeddable document routes: the inline preview (Fortknox's
# INLINE_DOCUMENT_SOURCE) and the PDF a signer reads, by token or as a signed-in signer.
EMBEDDABLE_SOURCES = [INLINE_DOCUMENT_SOURCE, "/api/signera/:token/document", "/api/signing/me/:signerId/document"]


def _embeddable_rules() -> list[re.Pattern[str]]:
  rules = []
  for source in EMBEDDABLE_SOURCES:
    pattern = re.sub(r":[A-Za-z]+", lambda _: r"([^/#?]+?)", re.escape(source))
    rules.append(re.compile(f"^{pattern}/?$", re.IGNORECASE))
  return rules


class TestPathSpacePartition:
  @CSP_AT_PIN
  def test_spells_the_matcher_from_the_shared_exclusion_list(self) -> None:
    # src/lib/security/csp.ts PROXY_MATCHER_EXCLUSIONS, spelled into src/proxy.ts config.matcher.
    exclusions = "|".join(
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
    assert PROXY_MATCHER == f"/((?!{exclusions}).*)"

  @pytest.mark.parametrize(
    "path",
    [
      "/",
      "/login",
      "/login.rsc",
      "/invoices/6f1c2a3e-1234-4bcd-9abc-0123456789ab",
      "/auth/callback",
      "/llms.txt",
      "/docs/api.md",
      "/robots.txt",
      "/robots.txt/x",
      "/sitemap.xml",
      "/sitemap.xml.gz",
      "/does/not/exist",
      "/api/settings",
      "/api/nonexistent",
      "/api/mcp-oauth/authorize",
      "/api/extensions/ext/arcim-migration/callback",
      "/api/v1/openapi.json",
      "/api/storage",
      "/api/storage/v1/object/sign/documents/a.pdf",
      "/api/storagefoo",
      "/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab",
      "/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab/inline",
      "/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd",
      "/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd",
      pytest.param("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/document", marks=CSP_AT_PIN),
      "/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/poll",
      pytest.param("/api/signing/me/6f1c2a3e-1234-4bcd-9abc-0123456789ab/document", marks=CSP_AT_PIN),
      "/_next/static/chunks/abc.js",
      "/_next/static/media/font.woff2",
      "/_next/image",
      "/_next/data/build-id/page",
      "/_next/data/build-id/page.json",
      "/favicon.ico",
      "/.well-known/oauth-authorization-server",
      "/.well-known/skills/index.json",
      "/rl/static/array.js",
      "/rl/e/",
      "/sw.js",
      "/sw-register.js",
      "/manifest.webmanifest",
      "/manifest.json",
      "/icons/icon-192.png",
      "/logo.svg",
      "/deep/path/photo.jpeg",
    ],
  )
  def test_gets_exactly_one_content_security_policy_source(self, path: str) -> None:
    proxy_re = _custom_group(PROXY_MATCHER, sensitive=True, trailing_slash=False)
    static_re = _custom_group(STATIC_POLICY_SOURCE, sensitive=False, trailing_slash=True)
    from_proxy = bool(proxy_re.match(path)) and proxy_owns_content_security_policy(path)
    from_static_rule = bool(static_re.match(path))
    from_embeddable_rules = [bool(rule.match(path)) for rule in _embeddable_rules()]
    assert [from_proxy, from_static_rule, *from_embeddable_rules].count(True) == 1

  # Crawlers fetch these anonymously; through the session layer every fetch was bounced to /login.
  @pytest.mark.parametrize("path", [pytest.param("/robots.txt", marks=CSP_AT_PIN), pytest.param("/sitemap.xml", marks=CSP_AT_PIN)])
  def test_never_runs_the_proxy_for(self, path: str) -> None:
    assert not _custom_group(PROXY_MATCHER, sensitive=True, trailing_slash=False).match(path)

  # The exclusions are anchored: only the exact crawler files skip the proxy, never a path that merely starts with
  # their names, and every signed-in or token page still gets its session and auth checks.
  @pytest.mark.parametrize(
    "path",
    [
      "/robots.txt/x",
      "/robots.txtx",
      "/sitemap.xml.gz",
      "/sitemap.xmlx",
      "/",
      "/login",
      "/invoices",
      "/invite/6f1c2a3e-token",
      "/payslip/6f1c2a3e-token",
      "/betala/6f1c2a3e-token",
      "/attest/6f1c2a3e-token",
      "/api/settings",
    ],
  )
  def test_still_runs_the_proxy_for(self, path: str) -> None:
    assert _custom_group(PROXY_MATCHER, sensitive=True, trailing_slash=False).match(path)
