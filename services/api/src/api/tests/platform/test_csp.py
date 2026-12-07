"""Port of src/lib/security/__tests__/csp.test.ts."""

import re

import pytest
from api.common.security import csp as csp_module
from api.common.security.csp import (
  CSP_NONCE_HEADER,
  CspOrigins,
  build_content_security_policy,
  csp_origins_from_env,
  generate_csp_nonce,
  proxy_owns_content_security_policy,
  request_csp_nonce,
)
from api.settings import Settings


def previous_policy(origins: CspOrigins, is_dev: bool) -> str:
  """The single static policy Accounted's next.config.ts shipped before the nonce policy, verbatim. Every directive
  except script-src must still come out byte-identical."""
  turnstile = " https://challenges.cloudflare.com" if origins.turnstile else ""
  return "; ".join(
    [
      "default-src 'self'",
      f"connect-src 'self' {origins.supabase_url} {origins.supabase_ws_url} https://*.supabase.co wss://*.supabase.co https://*.enablebanking.com",
      "style-src 'self' 'unsafe-inline' https://*.enablebanking.com",
      f"script-src 'self' 'unsafe-inline'{" 'unsafe-eval'" if is_dev else ''} https://*.enablebanking.com{turnstile}",
      "img-src 'self' data: blob: https:",
      "font-src 'self'",
      "worker-src 'self' blob:",
      "object-src 'self' blob:",
      f"frame-src 'self' blob: {origins.supabase_url}{turnstile}",
      "frame-ancestors 'none'",
    ]
  )


def directives(policy: str) -> dict[str, str]:
  out: dict[str, str] = {}
  for directive in policy.split("; "):
    name = directive.split(" ")[0]
    assert name not in out, f"duplicate directive {name}"
    out[name] = directive
  return out


def script_sources(policy: str) -> list[str]:
  directive = directives(policy).get("script-src")
  assert directive is not None
  return re.split(r"\s+", directive)[1:]


def get_script_nonce_from_header(csp: str) -> str | None:
  """Next.js's getScriptNonceFromHeader (next/dist/server/app-render/get-script-nonce-from-header), the oracle the TS
  test imported: the nonce Next reads back out of the policy to stamp its own scripts."""
  parts = [d.strip() for d in csp.split(";")]
  directive = next((d for d in parts if d.startswith("script-src")), None) or next((d for d in parts if d.startswith("default-src")), None)
  if directive is None:
    return None
  sources = [s.strip() for s in directive.split(" ")[1:]]
  nonce = next((s for s in sources if s.startswith("'nonce-") and len(s) > 8 and s.endswith("'")), None)
  if nonce is None:
    return None
  value = nonce[7:-1]
  if re.search(r"[&><  ]", value):
    raise ValueError("Nonce value from Content-Security-Policy contained HTML escape characters.")
  return value


HOSTED = CspOrigins(supabase_url="https://abcdefgh.supabase.co", supabase_ws_url="wss://abcdefgh.supabase.co", turnstile=False)
DOCKER = CspOrigins(supabase_url="__NEXT_PUBLIC_SUPABASE_URL__", supabase_ws_url="__NEXT_PUBLIC_SUPABASE_WS_URL__", turnstile=True)
UNCONFIGURED = CspOrigins(supabase_url="", supabase_ws_url="", turnstile=False)
NONCE = "q7Yl0bJk3vS2Zt6Hn1Xw9A=="
NONCE_SHAPE = re.compile(r"[A-Za-z0-9+/]{22}==")

ORIGINS = pytest.mark.parametrize("origins", [HOSTED, DOCKER, UNCONFIGURED], ids=["hosted", "docker sentinels", "unconfigured"])


class TestBuildContentSecurityPolicy:
  @ORIGINS
  @pytest.mark.parametrize("is_dev", [False, True])
  def test_keeps_every_directive_but_script_src_identical_to_the_previous_policy_plus_base_uri(self, origins: CspOrigins, is_dev: bool) -> None:
    before = directives(previous_policy(origins, is_dev))
    for nonce in (NONCE, None):
      after = directives(build_content_security_policy(origins=origins, nonce=nonce, is_dev=is_dev))
      assert list(after) == [*before, "base-uri"]
      for name, value in before.items():
        if name != "script-src":
          assert after[name] == value, name
      assert after["base-uri"] == "base-uri 'self'"

  @ORIGINS
  def test_nonce_policy_the_requests_nonce_plus_strict_dynamic_never_unsafe_inline(self, origins: CspOrigins) -> None:
    sources = script_sources(build_content_security_policy(origins=origins, nonce=NONCE, is_dev=False))
    assert f"'nonce-{NONCE}'" in sources
    assert "'strict-dynamic'" in sources
    assert "'unsafe-inline'" not in sources
    assert "'unsafe-eval'" not in sources

  @ORIGINS
  def test_static_policy_no_inline_script_at_all_and_no_strict_dynamic_without_a_nonce(self, origins: CspOrigins) -> None:
    sources = script_sources(build_content_security_policy(origins=origins, is_dev=False))
    assert sources[0] == "'self'"
    assert not any(s.startswith("'nonce-") for s in sources)
    assert "'strict-dynamic'" not in sources
    assert "'unsafe-inline'" not in sources

  def test_adds_unsafe_eval_in_development_only(self) -> None:
    for nonce in (NONCE, None):
      assert "'unsafe-eval'" in script_sources(build_content_security_policy(origins=HOSTED, nonce=nonce, is_dev=True))
      assert "'unsafe-eval'" not in script_sources(build_content_security_policy(origins=HOSTED, nonce=nonce, is_dev=False))

  def test_pins_the_exact_script_src_of_both_variants(self) -> None:
    assert (
      directives(build_content_security_policy(origins=DOCKER, nonce=NONCE, is_dev=False))["script-src"]
      == f"script-src 'self' 'nonce-{NONCE}' 'strict-dynamic' https://*.enablebanking.com https://challenges.cloudflare.com"
    )
    assert directives(build_content_security_policy(origins=HOSTED, is_dev=False))["script-src"] == "script-src 'self' https://*.enablebanking.com"

  def test_keeps_style_src_on_unsafe_inline_without_a_nonce(self) -> None:
    style = directives(build_content_security_policy(origins=HOSTED, nonce=NONCE, is_dev=False))["style-src"]
    assert style == "style-src 'self' 'unsafe-inline' https://*.enablebanking.com"

  def test_carries_a_nonce_nextjs_can_read_back_out_of_the_header(self) -> None:
    nonce = generate_csp_nonce()
    assert get_script_nonce_from_header(build_content_security_policy(origins=HOSTED, nonce=nonce, is_dev=False)) == nonce
    assert get_script_nonce_from_header(build_content_security_policy(origins=HOSTED, is_dev=False)) is None


class TestGenerateCspNonce:
  def test_is_128_bits_of_base64_and_unique_per_call(self) -> None:
    seen = set()
    for _ in range(1000):
      nonce = generate_csp_nonce()
      assert NONCE_SHAPE.fullmatch(nonce)
      seen.add(nonce)
    assert len(seen) == 1000


class TestRequestCspNonce:
  def test_returns_the_proxys_nonce_from_the_forwarded_request_header(self) -> None:
    assert request_csp_nonce({CSP_NONCE_HEADER: NONCE}) == NONCE

  @pytest.mark.parametrize("value", [None, "", 'abc" onload="x', "abc' 'unsafe-inline", "a b", NONCE + "\n"])
  def test_mints_a_fresh_nonce_instead_of_trusting(self, value: str | None) -> None:
    nonce = request_csp_nonce({} if value is None else {CSP_NONCE_HEADER: value})
    assert nonce != value
    assert NONCE_SHAPE.fullmatch(nonce)


class TestProxyOwnsContentSecurityPolicy:
  @pytest.mark.parametrize(
    "path",
    [
      "/",
      "/login",
      "/invoices/6f1c2a3e-1234-4bcd-9abc-0123456789ab",
      "/llms.txt",
      "/api/settings",
      "/api/mcp-oauth/authorize",
      "/api/extensions/enable-banking/callback",
      "/api/documents/abc",
      "/api/documents/abc/inline/extra",
      "/api/storagefoo",
      "/signera/abc",
      "/api/signera/abc",
      "/api/signera/abc/poll",
      "/api/signera/abc/document/extra",
      "/api/signing/me/abc",
      "/api/signing/me/abc/start",
    ],
  )
  def test_stamps(self, path: str) -> None:
    assert proxy_owns_content_security_policy(path) is True

  @pytest.mark.parametrize(
    "path",
    [
      "/api/storage",
      "/api/storage/v1/object/sign/documents/a.pdf",
      "/api/documents/6f1c2a3e-1234-4bcd-9abc-0123456789ab/inline",
      "/api/signera/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd/document",
      "/api/signing/me/6f1c2a3e-1234-4bcd-9abc-0123456789ab/document",
    ],
  )
  def test_leaves_to_its_headers_rule(self, path: str) -> None:
    assert proxy_owns_content_security_policy(path) is False


class TestCspOriginsFromEnv:
  def test_derives_the_realtime_origin_from_the_data_origin(self) -> None:
    # Accounted: NEXT_PUBLIC_SUPABASE_URL; Fortknox's browser talks to the API (FORTKNOX_API_BASE_URL).
    assert csp_origins_from_env({"FORTKNOX_API_BASE_URL": "https://abcdefgh.supabase.co", "FORTKNOX_TURNSTILE_SITE_KEY": ""}) == HOSTED
    assert csp_origins_from_env({"FORTKNOX_API_BASE_URL": "http://192.168.1.20:8000"}).supabase_ws_url == "ws://192.168.1.20:8000"

  def test_takes_an_explicit_realtime_origin_and_the_turnstile_site_key_as_given(self) -> None:
    env = {
      "FORTKNOX_API_BASE_URL": "__NEXT_PUBLIC_SUPABASE_URL__",
      "FORTKNOX_CSP_WS_URL": "__NEXT_PUBLIC_SUPABASE_WS_URL__",
      "FORTKNOX_TURNSTILE_SITE_KEY": "__NEXT_PUBLIC_TURNSTILE_SITE_KEY__",
    }
    assert csp_origins_from_env(env) == DOCKER

  def test_reads_the_settings_without_an_argument(self) -> None:
    origins = csp_origins_from_env()
    assert origins.supabase_ws_url.startswith(("ws://", "wss://"))

  def test_keeps_an_explicitly_empty_realtime_origin_from_the_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # `NEXT_PUBLIC_SUPABASE_WS_URL ?? derived`: an empty value is kept, only an unset one is derived.
    monkeypatch.setenv("FORTKNOX_CSP_WS_URL", "")
    assert Settings().CSP_WS_URL == ""
    monkeypatch.setattr(csp_module.settings, "CSP_WS_URL", "")
    assert csp_origins_from_env().supabase_ws_url == ""
    monkeypatch.setattr(csp_module.settings, "CSP_WS_URL", None)
    assert csp_origins_from_env().supabase_ws_url.startswith(("ws://", "wss://"))
