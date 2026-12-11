"""Platform branding values and the client-safe brand shape (ports of src/lib/branding/service.ts, public-brand.ts and
fonts.ts, tenancy.api.02).

get_branding() resolves the white-label values in three tiers, defaults < settings < override:

  - the defaults are Fortknox's own (PLAN 1: user-visible branding says Fortknox);
  - the settings tier is Accounted's NEXT_PUBLIC_BRANDING_* / BRANDING_* env vars as FORTKNOX_BRANDING_* fields
    (api.settings), read at call time; an empty value does not override. The app URL is FORTKNOX_FRONTEND_BASE_URL
    (Accounted's NEXT_PUBLIC_APP_URL);
  - register_branding_service() is the override tier Accounted's branding extension used (a fork's own values).

merge_client_branding layers a request's brand over those values; with no brand they come back untouched (the
additive guarantee for unbranded hosts). get_brand_font_pair maps a brand's font_key to the CSS variable pair.
"""

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Literal

from api.common.zod import js_trim
from api.companies.branding import Brand
from api.settings import settings

type NavDensity = Literal["standard", "slim"]


@dataclass(frozen=True, slots=True)
class BrandingConfig:
  """The platform's white-label values."""

  # Identity
  app_name: str
  app_description: str
  legal_entity: str
  # Contact
  support_email: str
  privacy_email: str
  security_email: str
  # The address auth mail is sent from (the "check your email" screen's mail deep link filters on it).
  auth_email_from: str
  # URLs
  app_url: str
  # Asset paths
  logo_path: str
  favicon_path: str
  apple_touch_icon_path: str
  pwa_icon_base_path: str
  # Colors
  theme_color: str
  manifest_theme_color: str
  manifest_background_color: str
  # Navigation
  hidden_nav_hrefs: list[str] = field(default_factory=list)
  # 'standard': the full sidebar; 'slim': the AI-first layout (four primary destinations, the rest collapsed).
  nav_density: NavDensity = "standard"


# The built-in mark; a deployment may set its own logo instead.
DEFAULT_LOGO_PATH = "/favicon.svg"


def _defaults() -> dict[str, Any]:
  return {
    "app_name": "Fortknox",
    "app_description": "Ekonomihantering",
    "legal_entity": "Fortknox",
    "support_email": "support@fortknox.example",
    "privacy_email": "privacy@fortknox.example",
    "security_email": "security@fortknox.example",
    "auth_email_from": "noreply@fortknox.example",
    "app_url": "https://app.fortknox.example",
    # The visible brand mark renders as text; this image path is the fallback for surfaces that need a file.
    "logo_path": DEFAULT_LOGO_PATH,
    "favicon_path": "/favicon.svg",
    "apple_touch_icon_path": "/icons/icon-192.png",
    "pwa_icon_base_path": "/icons",
    # SSR-initial browser-chrome color: matches the light --background.
    "theme_color": "#ffffff",
    "manifest_theme_color": "#1a1a1a",
    "manifest_background_color": "#ffffff",
    "hidden_nav_hrefs": [],
    "nav_density": "standard",
  }


_override: dict[str, Any] = {}


def register_branding_service(**partial: Any) -> None:
  """Replace the override tier with these fields (no arguments clears it)."""
  global _override
  unknown = set(partial) - {f.name for f in dataclasses.fields(BrandingConfig)}
  if unknown:
    raise TypeError(f"unknown branding fields: {sorted(unknown)}")
  _override = dict(partial)


def _settings_overrides() -> dict[str, Any]:
  o: dict[str, Any] = {}
  pairs = {
    "app_name": settings.BRANDING_APP_NAME,
    "app_description": settings.BRANDING_APP_DESCRIPTION,
    "legal_entity": settings.BRANDING_LEGAL_ENTITY,
    "support_email": settings.BRANDING_SUPPORT_EMAIL,
    "privacy_email": settings.BRANDING_PRIVACY_EMAIL,
    "security_email": settings.BRANDING_SECURITY_EMAIL,
    "auth_email_from": settings.BRANDING_AUTH_EMAIL_FROM,
    "app_url": settings.FRONTEND_BASE_URL,
    "logo_path": settings.BRANDING_LOGO_PATH,
    "favicon_path": settings.BRANDING_FAVICON_PATH,
    "apple_touch_icon_path": settings.BRANDING_APPLE_ICON_PATH,
    "pwa_icon_base_path": settings.BRANDING_PWA_ICON_BASE,
    "theme_color": settings.BRANDING_THEME_COLOR,
    "manifest_theme_color": settings.BRANDING_MANIFEST_THEME_COLOR,
    "manifest_background_color": settings.BRANDING_MANIFEST_BG_COLOR,
  }
  for key, value in pairs.items():
    if value:
      o[key] = value
  if settings.BRANDING_HIDDEN_NAV:
    hrefs = [t for t in (js_trim(s) for s in settings.BRANDING_HIDDEN_NAV.split(",")) if t]
    if hrefs:
      o["hidden_nav_hrefs"] = hrefs
  if settings.BRANDING_NAV_DENSITY in ("slim", "standard"):
    o["nav_density"] = settings.BRANDING_NAV_DENSITY
  return o


def get_branding() -> BrandingConfig:
  """The platform branding: defaults < settings < the registered override."""
  return BrandingConfig(**{**_defaults(), **_settings_overrides(), **_override})


# ── public-brand.ts ──────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PublicBrand:
  """The serializable subset of a Brand that may reach the browser (no ops-internal sender plumbing)."""

  app_name: str
  logo_url: str | None
  support_email: str
  auth_email_from: str | None
  brand_color: str
  font_key: str
  domain: str


def to_public_brand(brand: Brand) -> PublicBrand:
  return PublicBrand(
    app_name=brand.app_name,
    logo_url=brand.logo_url,
    support_email=brand.support_email,
    auth_email_from=brand.auth_email_from,
    brand_color=brand.brand_color,
    font_key=brand.font_key,
    domain=brand.domain,
  )


def merge_client_branding(base: BrandingConfig, brand: PublicBrand | None) -> dict[str, Any]:
  """The per-request brand layered over the platform values (ClientBranding: every BrandingConfig field plus
  `logo_url` and `brand`). No brand: the base values untouched, logo_url and brand None."""
  merged = dataclasses.asdict(base)
  if brand is None:
    return {**merged, "logo_url": None, "brand": None}
  return {
    **merged,
    "app_name": brand.app_name,
    "support_email": brand.support_email,
    "auth_email_from": brand.auth_email_from if brand.auth_email_from is not None else base.auth_email_from,
    "theme_color": brand.brand_color,
    "logo_url": brand.logo_url,
    "brand": brand,
  }


# ── fonts.ts ─────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BrandFontPair:
  # Value for the --font-display CSS variable.
  display: str
  # Value for the --font-body CSS variable.
  body: str


DEFAULT_FONT_KEY = "default"

# The curated menu (brands.font_key). 'default' is the app's own pair: None means no per-request override.
_FONT_MENU: dict[str, BrandFontPair | None] = {
  DEFAULT_FONT_KEY: None,
  # Lora + Source Sans 3: warm bookish serif over a neutral workhorse sans.
  "lora": BrandFontPair(display="var(--font-lora), Georgia, serif", body="var(--font-source-sans), system-ui, sans-serif"),
  # Fraunces + Work Sans: characterful old-style display with a plain geometric body.
  "fraunces": BrandFontPair(display="var(--font-fraunces), Georgia, serif", body="var(--font-work-sans), system-ui, sans-serif"),
  # Playfair Display + Public Sans: high-contrast editorial serif over a sober sans.
  "playfair": BrandFontPair(display="var(--font-playfair), Georgia, serif", body="var(--font-public-sans), system-ui, sans-serif"),
}


def get_brand_font_pair(font_key: str) -> BrandFontPair | None:
  """The CSS variable pair for a brand's font_key; None for the default pair and for unknown keys (fail open)."""
  if font_key in _FONT_MENU:
    return _FONT_MENU[font_key]
  return _FONT_MENU[DEFAULT_FONT_KEY]
