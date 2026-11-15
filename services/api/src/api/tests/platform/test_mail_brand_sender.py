"""Port of src/lib/email/__tests__/brand-sender.test.ts (the resolveBrandForCompany and getBranding mocks are fakes over
the tenancy stubs, tests/platform/mail_fakes.py)."""

import pytest
from api.mailer.brand_sender import BrandSender, get_base_url_for_brand, get_base_url_for_company, get_sender_for_brand, get_sender_for_company
from api.tests.platform.mail_fakes import BrandResolver, make_brand

pytestmark = pytest.mark.usefixtures("accounted_branding")


class TestGetSenderForBrand:
  def test_returns_platform_defaults_all_none_for_no_brand(self) -> None:
    assert get_sender_for_brand(None) == BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)

  def test_sends_from_the_brand_address_when_the_sender_domain_is_verified(self) -> None:
    brand = make_brand()
    assert get_sender_for_brand(brand) == BrandSender(from_name="Siffra", from_address="noreply@post.siffra.se", reply_to="support@siffra.se", brand=brand)

  def test_falls_back_to_the_via_platform_pattern_when_the_domain_is_unverified(self) -> None:
    brand = make_brand(sender_domain_status="pending")
    assert get_sender_for_brand(brand) == BrandSender(from_name="Siffra", from_address=None, reply_to="support@siffra.se", brand=brand)

  def test_falls_back_when_the_domain_is_verified_but_auth_email_from_is_missing(self) -> None:
    sender = get_sender_for_brand(make_brand(auth_email_from=None))
    assert sender.from_address is None
    assert sender.from_name == "Siffra"


class TestGetSenderForCompany:
  @pytest.mark.asyncio
  async def test_resolves_through_resolve_brand_for_company(self, brand_for_company: BrandResolver) -> None:
    brand_for_company.result = make_brand()
    sender = await get_sender_for_company("company-1")
    assert brand_for_company.calls == ["company-1"]
    assert sender.from_address == "noreply@post.siffra.se"

  @pytest.mark.asyncio
  async def test_returns_platform_defaults_for_a_brandless_company(self, brand_for_company: BrandResolver) -> None:
    brand_for_company.result = None
    sender = await get_sender_for_company("company-1")
    assert sender == BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)


class TestBaseUrls:
  def test_uses_the_brand_home_domain_when_a_brand_exists(self) -> None:
    assert get_base_url_for_brand(make_brand()) == "https://app.siffra.se"

  def test_uses_the_canonical_app_url_without_a_brand(self) -> None:
    assert get_base_url_for_brand(None) == "https://app.gnubok.se"

  @pytest.mark.asyncio
  async def test_get_base_url_for_company_resolves_the_brand_by_company(self, brand_for_company: BrandResolver) -> None:
    brand_for_company.result = make_brand()
    assert await get_base_url_for_company("company-1") == "https://app.siffra.se"
    brand_for_company.result = None
    assert await get_base_url_for_company("company-2") == "https://app.gnubok.se"
