"""Port of src/lib/security/__tests__/next-config-headers.test.ts: the edge half of the header contract (no framework
banner, and Content-Security-Policy only where the proxy does not set its nonce policy). The subject, next.config.ts
`poweredByHeader` and `headers()`, is api.common.security.headers."""

from api.common.security import headers
from api.common.security.csp import STATIC_POLICY_SOURCE, build_content_security_policy, csp_origins_from_env
from api.common.security.headers import HeaderRule, header_rules

CATCH_ALL = "/((?!api/documents/[^/]+/inline$).*)"
INLINE_DOCUMENT = "/api/documents/:id/inline"


def value_of(rule: HeaderRule, key: str) -> str | None:
  return next((header["value"] for header in rule["headers"] if header["key"].lower() == key.lower()), None)


class TestResponseHeaders:
  def test_does_not_send_x_powered_by(self) -> None:
    assert headers.POWERED_BY_HEADER is False

  def test_sets_csp_from_exactly_two_rules_the_static_policy_and_the_inline_document_preview(self) -> None:
    with_csp = [rule for rule in header_rules() if value_of(rule, "Content-Security-Policy") is not None]
    assert [rule["source"] for rule in with_csp] == [STATIC_POLICY_SOURCE, INLINE_DOCUMENT]

    static_rule = with_csp[0]
    assert value_of(static_rule, "Content-Security-Policy") == build_content_security_policy(origins=csp_origins_from_env(), is_dev=False)
    static_policy = value_of(static_rule, "Content-Security-Policy")
    assert static_policy is not None
    static_script_src = next(directive for directive in static_policy.split("; ") if directive.startswith("script-src"))
    assert "'unsafe-inline'" not in static_script_src

    # The inline preview keeps exactly the policy it had.
    assert value_of(with_csp[1], "Content-Security-Policy") == "frame-ancestors 'self'"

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
