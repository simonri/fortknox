"""The company's invoice branding on a self-billing invoice (crm#1367): port of
src/lib/supplier-invoices/self-billing/branding.ts (ported early by purchasing.delta.10).

The two colours and the logo, the issuer's identity as on its own invoices. A colour that is not a #rrggbb hex falls back
to the default ink.
"""

import re
from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.pdf.logo import embeddable_logo_url


class SelfBillingBranding(TypedDict):
  primaryColor: str
  accentColor: str
  # An embedded PNG data URL (common/pdf/logo.py), or None for no logo.
  logoUrl: str | None


DEFAULT_SELF_BILLING_BRANDING: SelfBillingBranding = {"primaryColor": "#1a1a1a", "accentColor": "#666666", "logoUrl": None}

_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


async def load_self_billing_branding(settings: Mapping[str, Any] | None) -> SelfBillingBranding:
  """The colours plus the logo, resolved the way the company's own invoices resolve it: shown unless the company switched
  the logo off."""
  settings = settings or {}

  def pick(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _HEX_COLOR.fullmatch(value) else fallback

  return {
    "primaryColor": pick(settings.get("invoice_primary_color"), DEFAULT_SELF_BILLING_BRANDING["primaryColor"]),
    "accentColor": pick(settings.get("invoice_accent_color"), DEFAULT_SELF_BILLING_BRANDING["accentColor"]),
    "logoUrl": await embeddable_logo_url(settings.get("logo_url")) if settings.get("invoice_show_logo") is not False else None,
  }
