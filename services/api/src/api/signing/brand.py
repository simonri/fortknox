"""Who a signing request shows as its sender (src/lib/signing/brand.ts).

Typed stub (RULINGS 1): the SigningSenderBrand shape, signing_sender_brand a PortStub. Needed by platform.api.09
(api.mailer.signing_mail_sender); corporate.api.07 ports the file.
"""

from dataclasses import dataclass
from uuid import UUID

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class SigningSenderBrand:
  # The company's own logo (a public storage URL), or None.
  logo_url: str | None
  # The "via" name: the brand's app name, else the platform's.
  platform_name: str


async def signing_sender_brand(company_id: UUID | str) -> SigningSenderBrand:
  raise PortStub("src/lib/signing/brand.ts:signingSenderBrand")
