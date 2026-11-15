"""Brand-aware outbound mail identity (WL-13); port of src/lib/email/brand-sender.ts.

THE RULE: every outbound mail is sent in the brand of the COMPANY it concerns, resolved via
resolve_brand_for_company (WL-12). These helpers are the ONLY entry points call sites use for sender identity and
link base URLs; a company without a brand gets exactly the platform values, byte for byte.

Sender chain (WL-04):
  1. Brand with a VERIFIED sender domain and an auth_email_from address: send from the brand address with the
     brand app name.
  2. Brand without a verified sender domain: ride the platform default address with the brand name alone as the
     display name (from_name set, no from_address; no "via <platform>"). DMARC-clean: the From domain stays ours.
  3. No brand: platform defaults (from_name/from_address/reply_to all None; the email service renders
     "<Platform> <FORTKNOX_MAIL_FROM>").
"""

from dataclasses import dataclass
from uuid import UUID

from api.companies import service as companies
from api.companies.service import Brand


@dataclass(frozen=True, slots=True)
class BrandSender:
  # Display name for the From header; None = platform default.
  from_name: str | None
  # Explicit From address; only set when the brand's sender domain is verified. None = platform default address.
  from_address: str | None
  # Reply-To; the brand's support address when a brand exists, else None.
  reply_to: str | None
  # The resolved brand, for callers that also need app_name/domain/logo.
  brand: Brand | None


def get_sender_for_brand(brand: Brand | None) -> BrandSender:
  """Pure mapping from a resolved brand to sender identity."""
  if brand is None:
    return BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)
  if brand.sender_domain_status == "verified" and brand.auth_email_from:
    return BrandSender(from_name=brand.app_name, from_address=brand.auth_email_from, reply_to=brand.support_email or None, brand=brand)
  # Unverified/pending/failed sender domain: the platform address under the brand's name.
  return BrandSender(from_name=brand.app_name, from_address=None, reply_to=brand.support_email or None, brand=brand)


async def get_sender_for_company(company_id: UUID | str) -> BrandSender:
  """Sender identity for mail concerning `company_id`. Host-independent and cron-safe: company -> team -> brand."""
  return get_sender_for_brand(await companies.resolve_brand_for_company(company_id))


def get_base_url_for_brand(brand: Brand | None) -> str:
  """Base URL mailed links should point at, given an already-resolved brand."""
  return f"https://{brand.domain}" if brand is not None else companies.get_branding().app_url


async def get_base_url_for_company(company_id: UUID | str) -> str:
  """Base URL for links in mail concerning `company_id`: the brand's home domain when the company's team has a
  brand, else the canonical app URL (get_branding().app_url)."""
  return get_base_url_for_brand(await companies.resolve_brand_for_company(company_id))
