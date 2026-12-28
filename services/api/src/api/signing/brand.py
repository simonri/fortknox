"""Who a signing request shows as its sender (port of src/lib/signing/brand.ts), on the signing page, in the mail and on the
Signeringsbevis page: the company's own logo (company_settings.logo_url) and the platform the request went out through, for
"Bolaget AB via Fortknox". The platform is the company's white-label brand when its team has one, else this install's app
name. A company without a logo gets None: callers draw its initials instead."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.companies.branding import resolve_brand_for_company
from api.companies.branding_config import get_branding
from api.signing import repository


@dataclass(frozen=True, slots=True)
class SigningSenderBrand:
  # The company's own logo (a public storage URL), or None.
  logo_url: str | None
  # The "via" name: the brand's app name, else the platform's.
  platform_name: str


async def signing_sender_brand(company_id: UUID | str, *, session: AsyncSession | None = None) -> SigningSenderBrand:
  """`session`: the caller's; a caller without one (a mail) reads on a session of its own."""
  if session is None:
    from api.worker import AsyncSessionMaker

    async with AsyncSessionMaker() as own:
      return await signing_sender_brand(company_id, session=own)
  logo_url = js_trim(await repository.company_logo_url(session, str(company_id)) or "") or None
  brand = await resolve_brand_for_company(company_id, session=session)
  return SigningSenderBrand(logo_url=logo_url, platform_name=brand.app_name if brand is not None else get_branding().app_name)
