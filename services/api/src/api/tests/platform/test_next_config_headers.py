"""Port of src/lib/security/__tests__/next-config-headers.test.ts: the edge half of the header contract (no framework
banner, and Content-Security-Policy only where the proxy does not set its nonce policy). The subject, next.config.ts
`poweredByHeader` and `headers()`, is api.common.security.headers.

Accounted compiled each `source` with Next.js (buildCustomRoute); there is no Next.js here, so `_source_regex` compiles
the two forms the rules use as path-to-regexp v6 does for headers() (case-insensitive, anchored): a lone custom group
`/(<group>)` and literal segments with `:name` parameters (`([^/#?]+?)`)."""

import re

import pytest
from api.common.security import headers
from api.common.security.csp import STATIC_POLICY_SOURCE, build_content_security_policy, csp_origins_from_env
from api.common.security.headers import HeaderRule, header_rules

CATCH_ALL = "/((?!api/documents/[^/]+/inline$|api/signera/[^/]+/document$|api/signing/me/[^/]+/document$).*)"
INLINE_DOCUMENT = "/api/documents/:id/inline"
# The PDF a signer reads, embedded on the signing page (<object>).
SIGNING_DOCUMENTS = ["/api/signera/:token/document", "/api/signing/me/:signerId/document"]
EMBEDDABLE_DOCUMENTS = [INLINE_DOCUMENT, *SIGNING_DOCUMENTS]


def value_of(rule: HeaderRule, key: str) -> str | None:
  return next((header["value"] for header in rule["headers"] if header["key"].lower() == key.lower()), None)


def _source_regex(source: str) -> re.Pattern[str]:
  if source.startswith("/(") and source.endswith(")"):
    body = f"/(?:{source[1:]})"
  else:
    body = re.sub(r":[A-Za-z]+", lambda _: r"([^/#?]+?)", re.escape(source))
  return re.compile(f"^{body}$", re.IGNORECASE)


class TestResponseHeaders:
  def test_does_not_send_x_powered_by(self) -> None:
    assert headers.POWERED_BY_HEADER is False

  def test_sets_csp_from_the_static_policy_and_the_embeddable_document_routes_only(self) -> None:
    with_csp = [rule for rule in header_rules() if value_of(rule, "Content-Security-Policy") is not None]
    assert [rule["source"] for rule in with_csp] == [STATIC_POLICY_SOURCE, *EMBEDDABLE_DOCUMENTS]

    static_rule = with_csp[0]
    assert value_of(static_rule, "Content-Security-Policy") == build_content_security_policy(origins=csp_origins_from_env(), is_dev=False)
    static_policy = value_of(static_rule, "Content-Security-Policy")
    assert static_policy is not None
    static_script_src = next(directive for directive in static_policy.split("; ") if directive.startswith("script-src"))
    assert "'unsafe-inline'" not in static_script_src

    # The inline preview keeps exactly the policy it had, and the signing PDF gets the same one.
    for rule in with_csp[1:]:
      assert value_of(rule, "Content-Security-Policy") == "frame-ancestors 'self'", rule["source"]

  def test_lets_the_embeddable_document_routes_be_framed_by_this_origin_only(self) -> None:
    rules = header_rules()
    for source in EMBEDDABLE_DOCUMENTS:
      rule = next((candidate for candidate in rules if candidate["source"] == source), None)
      assert rule is not None, source
      assert value_of(rule, "X-Frame-Options") == "SAMEORIGIN", source
      assert value_of(rule, "X-Content-Type-Options") == "nosniff", source

  def test_keeps_the_other_security_headers_on_the_catch_all_without_a_csp_of_its_own(self) -> None:
    catch_all = next((rule for rule in header_rules() if rule["source"] == CATCH_ALL), None)
    assert catch_all is not None
    assert [header["key"] for header in catch_all["headers"]] == [
      "Strict-Transport-Security",
      "X-Frame-Options",
      "X-Content-Type-Options",
      "Referrer-Policy",
      "Permissions-Policy",
    ]
    assert value_of(catch_all, "X-Frame-Options") == "DENY"

  # Two X-Frame-Options values on one response block the frame in Chromium, so every path gets exactly one: DENY from
  # the catch-all, or SAMEORIGIN from its embeddable document rule.
  @pytest.mark.parametrize(
    ("path", "expected"),
    [
      ("/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd", "DENY"),
      ("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd", "DENY"),
      ("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/poll", "DENY"),
      ("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/document/extra", "DENY"),
      ("/api/signing/me/6f1c2a3e-1234-4bcd-9abc-0123456789ab/start", "DENY"),
      ("/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab", "DENY"),
      ("/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab/inline", "SAMEORIGIN"),
      ("/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/document", "SAMEORIGIN"),
      ("/api/signing/me/6f1c2a3e-1234-4bcd-9abc-0123456789ab/document", "SAMEORIGIN"),
    ],
  )
  def test_gets_exactly_one_x_frame_options(self, path: str, expected: str) -> None:
    matching = [rule for rule in header_rules() if value_of(rule, "X-Frame-Options") is not None and _source_regex(rule["source"]).search(path)]
    assert [value_of(rule, "X-Frame-Options") for rule in matching] == [expected]
