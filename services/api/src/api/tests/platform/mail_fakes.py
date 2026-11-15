"""Stand-ins for the tenancy stubs the mail tests need (get_branding, resolve_brand_for_company/team), mirroring the
vi.mock()s of Accounted's src/lib/email/__tests__.

The TS tests either mock getBranding to `{appName: 'Accounted', appUrl: 'https://app.gnubok.se'}` or read the real
one, whose defaults are Accounted's (src/lib/branding/service.ts DEFAULT_BRANDING). Both are reproduced here so the
expected values stay the TS's own; tenancy's real get_branding (Fortknox branding) replaces neither.
"""

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from api.companies import service as companies
from api.companies.service import Brand, BrandingConfig

# src/lib/branding/service.ts DEFAULT_BRANDING with NEXT_PUBLIC_APP_URL unset.
ACCOUNTED_BRANDING = BrandingConfig(
  app_name="Accounted",
  app_description="Ekonomihantering",
  legal_entity="Arcim Technology AB",
  support_email="support@gnubok.se",
  privacy_email="privacy@gnubok.se",
  security_email="support@accounted.se",
  auth_email_from="noreply@gnubok.se",
  app_url="https://app.gnubok.se",
  logo_path="/accounted-icon.png",
  favicon_path="/favicon.ico",
  apple_touch_icon_path="/icons/icon-192.png",
  pwa_icon_base_path="/icons",
  theme_color="#ffffff",
  manifest_theme_color="#1a1a1a",
  manifest_background_color="#ffffff",
)


def make_brand(**overrides: Any) -> Brand:
  base = Brand(
    id="brand-1",
    team_id="team-1",
    domain="app.siffra.se",
    app_name="Siffra",
    logo_url=None,
    brand_color="#123456",
    chrome_color=None,
    font_key="default",
    support_email="support@siffra.se",
    auth_email_from="noreply@post.siffra.se",
    sender_domain="post.siffra.se",
    sender_domain_status="verified",
    resend_domain_id="rd-1",
    signup_mode="open",
  )
  return dataclasses.replace(base, **overrides)


class BrandResolver:
  """A recording fake for resolve_brand_for_company / resolve_brand_for_team (vi.fn().mockResolvedValue)."""

  def __init__(self) -> None:
    self.result: Brand | None = None
    self.error: BaseException | None = None
    self.calls: list[Any] = []

  async def __call__(self, key: Any) -> Brand | None:
    self.calls.append(key)
    if self.error is not None:
      raise self.error
    return self.result


@pytest.fixture
def accounted_branding(monkeypatch: pytest.MonkeyPatch) -> Iterator[BrandingConfig]:
  monkeypatch.setattr(companies, "get_branding", lambda: ACCOUNTED_BRANDING)
  yield ACCOUNTED_BRANDING


@pytest.fixture
def brand_for_company(monkeypatch: pytest.MonkeyPatch) -> BrandResolver:
  resolver = BrandResolver()
  monkeypatch.setattr(companies, "resolve_brand_for_company", resolver)
  return resolver


@pytest.fixture
def brand_for_team(monkeypatch: pytest.MonkeyPatch) -> BrandResolver:
  resolver = BrandResolver()
  monkeypatch.setattr(companies, "resolve_brand_for_team", resolver)
  return resolver
