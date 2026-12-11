"""Ports of the branding library tests:

- src/lib/branding/__tests__/service.test.ts (13)
- src/lib/branding/__tests__/public-brand.test.ts (4; the it-count of the file, 3 cases plus toPublicBrand)
- src/lib/branding/__tests__/fonts.test.ts (4)
- src/lib/branding/__tests__/resolve.test.ts (21)
- src/lib/branding/__tests__/brand-style.test.ts (13)

The defaults are Fortknox's (PLAN 1, user-visible branding), so the service cases that pinned Accounted's default
values pin Fortknox's; the scenarios are the TS's. The resolver cases run against brands rows in the migrated database
through a session wrapper that counts the queries (the TS counted supabase.from calls). getContrastRatio is an
invoicing stub: a faithful copy of contrast-check.ts stands in while it is one.
"""

import math
import re
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import branding, branding_config
from api.companies.brand_style import build_brand_vars_css, hex_to_hsl_triplet
from api.companies.branding import (
  Brand,
  clear_brand_cache,
  derive_chrome_color,
  get_effective_chrome,
  is_brand_color_accessible,
  normalize_host,
  resolve_brand_by_host,
  resolve_brand_for_company,
)
from api.companies.branding_config import (
  DEFAULT_FONT_KEY,
  PublicBrand,
  get_brand_font_pair,
  get_branding,
  merge_client_branding,
  register_branding_service,
  to_public_brand,
)
from api.invoices import service as invoices
from api.models.user import User
from api.settings import settings
from api.tests.tenancy.conftest import fake_while_stubbed, make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def contrast_ratio_copy(hex_fg: str, hex_bg: str) -> float:
  """src/lib/invoices/contrast-check.ts getContrastRatio, verbatim."""

  def luminance(hex_color: str) -> float:
    m = re.fullmatch(r"#([0-9A-Fa-f]{6})", hex_color.strip())
    if not m:
      raise ValueError(f"Invalid hex color: {hex_color}")
    value = m.group(1)

    def lin(c: float) -> float:
      return c / 12.92 if c <= 0.03928 else math.pow((c + 0.055) / 1.055, 2.4)

    r, g, b = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)

  l1, l2 = luminance(hex_fg), luminance(hex_bg)
  return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


@pytest.fixture(autouse=True)
def contrast(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, invoices, "get_contrast_ratio", contrast_ratio_copy, "#ffffff", "#000000")


# ── service.test.ts ──────────────────────────────────────────────────────────────────────────────────────────

ENV_KEYS = [
  "BRANDING_APP_NAME",
  "BRANDING_APP_DESCRIPTION",
  "BRANDING_LEGAL_ENTITY",
  "BRANDING_SUPPORT_EMAIL",
  "BRANDING_PRIVACY_EMAIL",
  "BRANDING_SECURITY_EMAIL",
  "BRANDING_AUTH_EMAIL_FROM",
  "BRANDING_LOGO_PATH",
  "BRANDING_FAVICON_PATH",
  "BRANDING_APPLE_ICON_PATH",
  "BRANDING_PWA_ICON_BASE",
  "BRANDING_THEME_COLOR",
  "BRANDING_MANIFEST_THEME_COLOR",
  "BRANDING_MANIFEST_BG_COLOR",
  "BRANDING_HIDDEN_NAV",
  "BRANDING_NAV_DENSITY",
]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
  for key in ENV_KEYS:
    monkeypatch.setattr(settings, key, "")

  def set_env(key: str, value: str) -> None:
    monkeypatch.setattr(settings, key, value)

  yield set_env
  register_branding_service()


class TestBrandingService:
  def test_returns_fortknox_defaults_when_nothing_is_overridden(self, env: Any) -> None:
    b = get_branding()
    assert b.app_name == "Fortknox"
    assert b.app_description == "Ekonomihantering"
    assert b.legal_entity == "Fortknox"
    assert b.support_email == "support@fortknox.example"
    assert b.privacy_email == "privacy@fortknox.example"
    assert b.security_email == "security@fortknox.example"
    assert b.auth_email_from == "noreply@fortknox.example"
    assert b.logo_path == "/favicon.svg"
    assert b.favicon_path == "/favicon.svg"
    assert b.apple_touch_icon_path == "/icons/icon-192.png"
    assert b.pwa_icon_base_path == "/icons"
    assert b.theme_color == "#ffffff"
    assert b.manifest_theme_color == "#1a1a1a"
    assert b.manifest_background_color == "#ffffff"
    assert b.hidden_nav_hrefs == []
    assert b.nav_density == "standard"
    assert b.app_url == settings.FRONTEND_BASE_URL

  def test_accepts_nav_density_slim(self, env: Any) -> None:
    env("BRANDING_NAV_DENSITY", "slim")
    assert get_branding().nav_density == "slim"

  def test_ignores_invalid_nav_density_values(self, env: Any) -> None:
    env("BRANDING_NAV_DENSITY", "compact")
    assert get_branding().nav_density == "standard"

  def test_extension_override_can_set_nav_density(self, env: Any) -> None:
    register_branding_service(nav_density="slim")
    assert get_branding().nav_density == "slim"

  def test_parses_hidden_nav_as_comma_separated_hrefs(self, env: Any) -> None:
    env("BRANDING_HIDDEN_NAV", "/salary,/salary/employees,/customers")
    assert get_branding().hidden_nav_hrefs == ["/salary", "/salary/employees", "/customers"]

  def test_trims_whitespace_and_drops_empty_entries_in_hidden_nav_list(self, env: Any) -> None:
    env("BRANDING_HIDDEN_NAV", " /salary , ,/customers, ")
    assert get_branding().hidden_nav_hrefs == ["/salary", "/customers"]

  def test_trims_hidden_nav_hrefs_as_string_prototype_trim_does(self, env: Any) -> None:
    """Not a TS case: JS trim strips a BOM and keeps U+001F / U+0085, which str.strip would drop."""
    env("BRANDING_HIDDEN_NAV", "\ufeff/salary\ufeff,\x1f/customers,/invoices\x85")
    assert get_branding().hidden_nav_hrefs == ["/salary", "\x1f/customers", "/invoices\x85"]

  def test_empty_hidden_nav_keeps_default_empty_list(self, env: Any) -> None:
    env("BRANDING_HIDDEN_NAV", "")
    assert get_branding().hidden_nav_hrefs == []

  def test_extension_override_replaces_hidden_nav_hrefs(self, env: Any) -> None:
    env("BRANDING_HIDDEN_NAV", "/salary")
    register_branding_service(hidden_nav_hrefs=["/customers", "/suppliers"])
    assert get_branding().hidden_nav_hrefs == ["/customers", "/suppliers"]

  def test_env_vars_override_defaults(self, env: Any) -> None:
    env("BRANDING_APP_NAME", "Holdio")
    env("BRANDING_SUPPORT_EMAIL", "hello@holdio.se")
    env("BRANDING_LOGO_PATH", "/holdio-logo.svg")
    env("BRANDING_AUTH_EMAIL_FROM", "noreply@holdio.se")
    b = get_branding()
    assert b.app_name == "Holdio"
    assert b.support_email == "hello@holdio.se"
    assert b.logo_path == "/holdio-logo.svg"
    assert b.auth_email_from == "noreply@holdio.se"
    assert b.app_description == "Ekonomihantering"

  def test_extension_override_beats_env_vars(self, env: Any) -> None:
    env("BRANDING_APP_NAME", "EnvName")
    register_branding_service(app_name="ExtensionName")
    assert get_branding().app_name == "ExtensionName"

  def test_extension_partial_override_leaves_untouched_fields_at_default(self, env: Any) -> None:
    register_branding_service(app_name="Holdio")
    b = get_branding()
    assert b.app_name == "Holdio"
    assert b.legal_entity == "Fortknox"
    assert b.support_email == "support@fortknox.example"

  def test_empty_string_env_var_does_not_override(self, env: Any) -> None:
    env("BRANDING_APP_NAME", "")
    assert get_branding().app_name == "Fortknox"

  def test_clearing_extension_override_returns_to_env_default_resolution(self, env: Any) -> None:
    register_branding_service(app_name="Holdio")
    assert get_branding().app_name == "Holdio"
    register_branding_service()
    assert get_branding().app_name == "Fortknox"


# ── public-brand.test.ts ─────────────────────────────────────────────────────────────────────────────────────

FULL_BRAND = Brand(
  id="brand-1",
  team_id="team-1",
  domain="app.siffra.se",
  app_name="Siffra",
  logo_url="https://cdn.example.com/storage/v1/object/public/brand-logos/siffra.png",
  brand_color="#2563eb",
  chrome_color=None,
  font_key="default",
  support_email="support@siffra.se",
  auth_email_from=None,
  sender_domain="mail.siffra.se",
  sender_domain_status="verified",
  resend_domain_id="rd_123",
  signup_mode="open",
)


class TestToPublicBrand:
  def test_keeps_only_the_client_safe_fields(self) -> None:
    pub = to_public_brand(FULL_BRAND)
    assert pub == PublicBrand(
      app_name="Siffra",
      logo_url=FULL_BRAND.logo_url,
      support_email="support@siffra.se",
      auth_email_from=None,
      brand_color="#2563eb",
      font_key="default",
      domain="app.siffra.se",
    )
    # Ops-internal email plumbing must never cross to the client.
    for internal in ("sender_domain", "sender_domain_status", "resend_domain_id", "team_id"):
      assert not hasattr(pub, internal)


class TestMergeClientBranding:
  def test_returns_plain_get_branding_values_when_there_is_no_brand(self) -> None:
    base = get_branding()
    merged = merge_client_branding(base, None)
    assert merged["brand"] is None
    assert merged["logo_url"] is None
    for key, value in branding_config.dataclasses.asdict(base).items():
      assert merged[key] == value
    assert merged["app_name"] == base.app_name
    assert merged["support_email"] == base.support_email
    assert merged["auth_email_from"] == base.auth_email_from
    assert merged["theme_color"] == base.theme_color
    assert merged["logo_path"] == base.logo_path

  def test_layers_brand_values_over_the_defaults_when_a_brand_is_active(self) -> None:
    base = get_branding()
    pub = to_public_brand(FULL_BRAND)
    merged = merge_client_branding(base, pub)
    assert merged["app_name"] == "Siffra"
    assert merged["support_email"] == "support@siffra.se"
    assert merged["theme_color"] == "#2563eb"
    assert merged["logo_url"] == FULL_BRAND.logo_url
    assert merged["brand"] == pub
    assert merged["logo_path"] == base.logo_path
    assert merged["app_description"] == base.app_description

  def test_falls_back_to_the_default_auth_email_from_when_the_brand_has_none(self) -> None:
    base = get_branding()
    without = branding_config.dataclasses.replace(to_public_brand(FULL_BRAND), auth_email_from=None)
    assert merge_client_branding(base, without)["auth_email_from"] == base.auth_email_from
    with_from = branding_config.dataclasses.replace(to_public_brand(FULL_BRAND), auth_email_from="noreply@siffra.se")
    assert merge_client_branding(base, with_from)["auth_email_from"] == "noreply@siffra.se"


# ── fonts.test.ts ────────────────────────────────────────────────────────────────────────────────────────────


class TestGetBrandFontPair:
  def test_returns_none_for_the_default_key(self) -> None:
    assert get_brand_font_pair(DEFAULT_FONT_KEY) is None

  def test_falls_back_to_the_default_pair_for_unknown_keys(self) -> None:
    assert get_brand_font_pair("comic-sans") is None
    assert get_brand_font_pair("") is None

  def test_resolves_each_curated_menu_entry(self) -> None:
    lora, fraunces, playfair = get_brand_font_pair("lora"), get_brand_font_pair("fraunces"), get_brand_font_pair("playfair")
    assert lora is not None and fraunces is not None and playfair is not None
    assert (lora.display, lora.body) == ("var(--font-lora), Georgia, serif", "var(--font-source-sans), system-ui, sans-serif")
    assert (fraunces.display, fraunces.body) == ("var(--font-fraunces), Georgia, serif", "var(--font-work-sans), system-ui, sans-serif")
    assert (playfair.display, playfair.body) == ("var(--font-playfair), Georgia, serif", "var(--font-public-sans), system-ui, sans-serif")

  def test_is_not_fooled_by_object_prototype_property_names(self) -> None:
    assert get_brand_font_pair("toString") is None
    assert get_brand_font_pair("hasOwnProperty") is None
    assert get_brand_font_pair("__class__") is None


# ── resolve.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class CountingSession:
  """The resolver's session, counting the queries that reach the database; `fail` makes the next one raise."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.statements: list[tuple[str, dict[str, Any]]] = []
    self.fail = False

  async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
    self.statements.append((str(statement), dict(params or {})))
    if self.fail:
      self.fail = False
      raise RuntimeError("boom")
    return await self.session.execute(statement, params)

  def calls_on(self, table: str) -> list[dict[str, Any]]:
    return [params for sql, params in self.statements if f"FROM {table}" in sql]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


async def insert_brand_row(session: AsyncSession, user: User, *, domain: str = "app.siffra.se", brand_color: str = "#2563eb") -> UUID:
  team_id = await new_team(session, user, kind="byra")
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, support_email, signup_mode)
      VALUES (:id, :t, :d, 'Siffra', :c, 'support@siffra.se', 'open')
    """),
    {"id": uuid4(), "t": team_id, "d": domain, "c": brand_color},
  )
  return team_id


@pytest.mark.asyncio
class TestNormalizeHost:
  async def test_lowercases_and_strips_port_and_trailing_dot(self) -> None:
    assert normalize_host("APP.SIFFRA.SE:3000") == "app.siffra.se"
    assert normalize_host(" app.siffra.se. ") == "app.siffra.se"
    assert normalize_host("app.siffra.se") == "app.siffra.se"


@pytest.mark.asyncio
class TestResolveBrandByHost:
  async def test_resolves_a_brand_row_and_maps_it(self, session: AsyncSession, user: User) -> None:
    team_id = await insert_brand_row(session, user)
    counting = CountingSession(session)
    brand = await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert brand is not None
    assert (brand.team_id, brand.domain, brand.app_name, brand.logo_url, brand.favicon_url) == (str(team_id), "app.siffra.se", "Siffra", None, None)
    assert (brand.brand_color, brand.chrome_color, brand.font_key, brand.support_email, brand.auth_email_from) == (
      "#2563eb",
      None,
      "default",
      "support@siffra.se",
      None,
    )
    assert (brand.sender_domain, brand.sender_domain_status, brand.resend_domain_id, brand.signup_mode) == (None, "unverified", None, "open")
    assert counting.calls_on("brands") == [{"d": "app.siffra.se"}]

  async def test_normalizes_the_host_and_shares_the_cache_entry(self, session: AsyncSession, user: User) -> None:
    await insert_brand_row(session, user)
    counting = CountingSession(session)
    first = await resolve_brand_by_host("APP.SIFFRA.SE:3000", session=counting)  # type: ignore[arg-type]
    assert first is not None and first.domain == "app.siffra.se"
    assert counting.calls_on("brands") == [{"d": "app.siffra.se"}]
    second = await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert second is not None and second.id == first.id
    assert len(counting.statements) == 1

  async def test_returns_none_for_unknown_hosts_and_caches_the_miss(self, session: AsyncSession) -> None:
    counting = CountingSession(session)
    assert await resolve_brand_by_host("app.gnubok.se", session=counting) is None  # type: ignore[arg-type]
    assert await resolve_brand_by_host("app.gnubok.se", session=counting) is None  # type: ignore[arg-type]
    assert len(counting.statements) == 1

  async def test_returns_none_without_touching_the_database_for_an_empty_host(self, session: AsyncSession) -> None:
    counting = CountingSession(session)
    assert await resolve_brand_by_host("", session=counting) is None  # type: ignore[arg-type]
    assert counting.statements == []

  async def test_expires_cache_entries_after_the_ttl(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_brand_row(session, user)
    now = [1000.0]
    monkeypatch.setattr(branding.time, "monotonic", lambda: now[0])
    counting = CountingSession(session)
    await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    now[0] += 59
    await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert len(counting.statements) == 1
    now[0] += 2
    await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert len(counting.statements) == 2

  async def test_does_not_cache_a_query_error(self, session: AsyncSession, user: User) -> None:
    await insert_brand_row(session, user)
    counting = CountingSession(session)
    counting.fail = True
    assert await resolve_brand_by_host("app.siffra.se", session=counting) is None  # type: ignore[arg-type]
    brand = await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert brand is not None and brand.app_name == "Siffra"
    assert len(counting.statements) == 2


@pytest.mark.asyncio
class TestResolveBrandForCompany:
  async def test_resolves_companies_team_id_to_brands_team_id(self, session: AsyncSession, user: User) -> None:
    team_id = await insert_brand_row(session, user)
    company_id = await make_company(session, user, team_id=team_id)
    counting = CountingSession(session)
    brand = await resolve_brand_for_company(company_id, session=counting)  # type: ignore[arg-type]
    assert brand is not None and brand.team_id == str(team_id)
    assert counting.calls_on("companies") == [{"c": str(company_id)}]
    assert counting.calls_on("brands") == [{"t": team_id}]

  async def test_returns_none_and_caches_when_the_company_has_no_team(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    counting = CountingSession(session)
    assert await resolve_brand_for_company(company_id, session=counting) is None  # type: ignore[arg-type]
    assert await resolve_brand_for_company(company_id, session=counting) is None  # type: ignore[arg-type]
    assert len(counting.statements) == 1
    assert counting.calls_on("brands") == []

  async def test_returns_none_when_the_company_does_not_exist(self, session: AsyncSession) -> None:
    assert await resolve_brand_for_company(uuid4(), session=session) is None

  async def test_returns_none_when_the_team_has_no_brand_and_caches_per_company(self, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user, kind="byra")
    company_id = await make_company(session, user, team_id=team_id)
    counting = CountingSession(session)
    assert await resolve_brand_for_company(company_id, session=counting) is None  # type: ignore[arg-type]
    assert await resolve_brand_for_company(company_id, session=counting) is None  # type: ignore[arg-type]
    assert len(counting.statements) == 2


class TestDeriveChromeColor:
  def test_derives_a_deterministic_deep_chrome_tone(self) -> None:
    assert derive_chrome_color("#2563eb") == "#1c263b"
    assert derive_chrome_color("#2563eb") == "#1c263b"
    assert derive_chrome_color("#dc2626") == "#3b1c1c"
    assert derive_chrome_color("#304D83") == "#1c273b"

  def test_keeps_near_achromatic_brand_colors_neutral(self) -> None:
    assert derive_chrome_color("#1a1a1a") == "#262626"

  def test_always_emits_a_six_digit_lowercase_hex_color(self) -> None:
    for value in ("#ffffff", "#000000", "#00ff00", "#ABCDEF"):
      assert re.fullmatch(r"#[0-9a-f]{6}", derive_chrome_color(value))

  def test_throws_on_invalid_input(self) -> None:
    with pytest.raises(ValueError, match="Invalid hex color"):
      derive_chrome_color("blue")


class TestGetEffectiveChrome:
  def test_prefers_the_explicit_chrome_color_override(self) -> None:
    assert get_effective_chrome("#2563eb", "#101418") == "#101418"

  def test_derives_from_the_brand_color_when_no_override_is_set(self) -> None:
    assert get_effective_chrome("#2563eb", None) == "#1c263b"


class TestIsBrandColorAccessible:
  def test_accepts_colors_where_white_text_clears_4_5(self) -> None:
    assert is_brand_color_accessible("#1a1a1a") is True
    assert is_brand_color_accessible("#2563eb") is True

  def test_rejects_colors_where_white_text_fails_4_5(self) -> None:
    assert is_brand_color_accessible("#ffff00") is False
    assert is_brand_color_accessible("#ffffff") is False

  def test_rejects_invalid_hex_strings_instead_of_throwing(self) -> None:
    assert is_brand_color_accessible("blue") is False
    assert is_brand_color_accessible("#12345") is False
    assert is_brand_color_accessible("") is False


@pytest.mark.asyncio
class TestClearBrandCache:
  async def test_forces_the_next_resolution_back_to_the_database(self, session: AsyncSession, user: User) -> None:
    await insert_brand_row(session, user)
    counting = CountingSession(session)
    await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    clear_brand_cache()
    await resolve_brand_by_host("app.siffra.se", session=counting)  # type: ignore[arg-type]
    assert len(counting.statements) == 2


# ── brand-style.test.ts ──────────────────────────────────────────────────────────────────────────────────────

# Siffra blue: passes the white-text gate, lightness ~53% (above the dark-mode lift threshold).
ACCESSIBLE_BLUE = "#2563eb"
# White text on this yellow is nowhere near 4.5:1.
INACCESSIBLE_YELLOW = "#ffd500"
# Deep green (L ~20%): passes the gate but disappears on dark surfaces, so the dark theme lifts it.
DARK_GREEN = "#14532d"


def css_for(brand_color: str, chrome_color: str | None = None) -> str:
  css = build_brand_vars_css(brand_color, chrome_color)
  assert css is not None
  return css


class TestHexToHslTriplet:
  def test_converts_hex_to_the_triplet_format(self) -> None:
    assert hex_to_hsl_triplet("#ffffff") == "0 0% 100%"
    assert hex_to_hsl_triplet("#000000") == "0 0% 0%"
    assert hex_to_hsl_triplet("#2563eb") == "221 83% 53%"

  def test_accepts_uppercase_hex_and_surrounding_whitespace(self) -> None:
    assert hex_to_hsl_triplet(" #2563EB ") == "221 83% 53%"

  def test_rounds_an_exact_half_up_as_math_round_does(self) -> None:
    """Not a TS case: #000528's hue is exactly 232.5, which Math.round takes to 233 (Python's round would give 232)."""
    assert hex_to_hsl_triplet("#000528") == "233 100% 8%"

  def test_returns_none_for_anything_that_is_not_a_6_digit_hex_color(self) -> None:
    for value in ("#fff", "#12345", "2563eb", "blue", ""):
      assert hex_to_hsl_triplet(value) is None


class TestBuildBrandVarsCss:
  def test_emits_the_brand_variables_in_both_the_light_and_the_dark_block(self) -> None:
    css = css_for(ACCESSIBLE_BLUE)
    assert "html[data-brand]:not(.dark) {" in css
    assert "html[data-brand].dark {" in css
    triplet = hex_to_hsl_triplet(ACCESSIBLE_BLUE)
    light, dark = css.split("html[data-brand].dark")[0], css.split("html[data-brand].dark")[1]
    for block in (light, dark):
      assert f"--primary: {triplet};" in block
      assert "--primary-foreground: 0 0% 100%;" in block
      assert f"--ring: {triplet};" in block

  def test_sets_frame_to_the_derived_chrome_when_no_override_is_stored(self) -> None:
    assert f"--frame: {hex_to_hsl_triplet(derive_chrome_color(ACCESSIBLE_BLUE))};" in css_for(ACCESSIBLE_BLUE)

  def test_sets_frame_to_the_explicit_chrome_override_when_stored(self) -> None:
    css = css_for(ACCESSIBLE_BLUE, "#101820")
    assert f"--frame: {hex_to_hsl_triplet('#101820')};" in css
    assert f"--frame: {hex_to_hsl_triplet(derive_chrome_color(ACCESSIBLE_BLUE))};" not in css

  def test_scopes_light_sidebar_text_tokens_to_the_frame_sidebar(self) -> None:
    css = css_for(ACCESSIBLE_BLUE)
    assert "html[data-brand] nav[data-shell-rail] {" in css
    sidebar = css.split("nav[data-shell-rail]")[1]
    assert "--foreground: 0 0% 98%;" in sidebar
    # The active area's icon and name and the create button are in the strong ink: light on the deep tone.
    assert "--strong: 0 0% 98%;" in sidebar.split("nav[data-mobile-nav]")[0]
    assert "--muted-foreground: 0 0% 75%;" in sidebar
    assert "--primary: 0 0% 98%;" in sidebar
    assert f"--primary-foreground: {hex_to_hsl_triplet(derive_chrome_color(ACCESSIBLE_BLUE))};" in sidebar
    assert "--secondary: " in sidebar
    assert "--muted: " in sidebar
    assert "--border: " in sidebar

  def test_lifts_primary_and_ring_in_the_dark_block_for_a_dark_brand_color(self) -> None:
    light, dark = css_for(DARK_GREEN).split("html[data-brand].dark")
    source = hex_to_hsl_triplet(DARK_GREEN)
    assert source is not None
    lifted = re.sub(r"\d+%$", "62%", source)
    assert lifted != source
    assert f"--primary: {source};" in light
    assert f"--ring: {source};" in light
    assert f"--primary: {lifted};" in dark
    assert f"--ring: {lifted};" in dark
    assert f"--ring: {source};" not in dark

  def test_flips_dark_mode_button_text_dark_when_white_fails_on_the_lifted_tone(self) -> None:
    light, dark = css_for(DARK_GREEN).split("html[data-brand].dark")
    assert "--primary-foreground: 0 0% 100%;" in light
    assert "--primary-foreground: 0 0% 10%;" in dark.split(".bg-frame")[0]

  def test_keeps_a_light_enough_brand_color_unchanged_in_dark_mode(self) -> None:
    dark = css_for(ACCESSIBLE_BLUE).split("html[data-brand].dark")[1].split(".bg-frame")[0]
    triplet = hex_to_hsl_triplet(ACCESSIBLE_BLUE)
    assert f"--primary: {triplet};" in dark
    assert f"--ring: {triplet};" in dark
    assert "--primary-foreground: 0 0% 100%;" in dark

  def test_scopes_deep_chrome_tokens_to_the_mobile_bottom_nav(self) -> None:
    css = css_for(ACCESSIBLE_BLUE)
    assert "html[data-brand] nav[data-mobile-nav] {" in css
    nav = css.split("nav[data-mobile-nav]")[1]
    chrome = hex_to_hsl_triplet(derive_chrome_color(ACCESSIBLE_BLUE))
    assert f"--card: {chrome};" in nav
    assert "--muted-foreground: 0 0% 75%;" in nav
    assert "--primary: 0 0% 98%;" in nav
    assert f"--primary-foreground: {chrome};" in nav
    assert "--border: " in nav

  def test_fails_open_when_the_brand_color_fails_the_accessibility_gate(self) -> None:
    assert build_brand_vars_css(INACCESSIBLE_YELLOW, None) is None

  def test_fails_open_on_invalid_brand_or_chrome_hex(self) -> None:
    assert build_brand_vars_css("not-a-color", None) is None
    assert build_brand_vars_css("#12345", None) is None
    assert build_brand_vars_css(ACCESSIBLE_BLUE, "nonsense") is None
