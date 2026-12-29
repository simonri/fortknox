"""Who the signing mails say they are from, and the logo they carry; port of src/lib/email/signing-mail-sender.ts.

A company without a white-label brand sends as "<company> via <platform>" on the platform's default address: the
recipient sees whose document it is, the From domain stays ours (DMARC-clean), the way Scrive and DocuSign send. A
company with a brand keeps the WL-13 identity of brand_sender unchanged (product call: no "via" for brands). Only the
signing mails use this; every other mail keeps get_sender_for_company as is.
"""

from dataclasses import dataclass
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.companies import service as companies
from api.logging import Logger
from api.mailer import brand_sender
from api.signing import brand as signing_brand
from api.signing import logo as signing_logo

_log: Logger = structlog.get_logger("email.signing-sender")


@dataclass(frozen=True, slots=True)
class SigningFromIdentity:
  from_name: str | None
  from_address: str | None
  reply_to: str | None


@dataclass(frozen=True, slots=True)
class SigningMailIdentity:
  from_name: str | None
  from_address: str | None
  reply_to: str | None
  # The platform the mail went out through, for the footer.
  platform_name: str
  # The company logo, or None to draw its initials.
  logo: signing_logo.MailLogo | None


def _warn(what: str, company_id: UUID | str, err: BaseException) -> None:
  _log.warning(f"signing mail {what} unavailable, sending without it", companyId=str(company_id), error=str(err))


def signing_from_identity(sender: brand_sender.BrandSender, company_name: str, platform_name: str) -> SigningFromIdentity:
  """The From identity: the brand's own (WL-13) when there is one, else "<company> via <platform>" on our address."""
  if sender.brand is not None:
    return SigningFromIdentity(from_name=sender.from_name, from_address=sender.from_address, reply_to=sender.reply_to)
  company = js_trim(company_name)
  return SigningFromIdentity(from_name=f"{company} via {platform_name}" if company else platform_name, from_address=None, reply_to=None)


async def _signing_brand(session: AsyncSession, company_id: UUID | str) -> signing_brand.SigningSenderBrand | None:
  try:
    async with session.begin_nested():
      return await signing_brand.signing_sender_brand(company_id, session=session)
  except Exception as err:
    _warn("brand", company_id, err)
    return None


async def resolve_signing_mail_identity(session: AsyncSession, company_id: UUID | str, company_name: str) -> SigningMailIdentity:
  """The identity for a signing mail about `company_id`. The logo is a nicety: when it cannot be read the mail draws
  the initials, and it never stops the mail."""
  # One after the other where the TS ran both at once: the two reads may share the request's database session.
  sender = await brand_sender.get_sender_for_company(company_id)
  brand = await _signing_brand(session, company_id)
  if brand is not None:
    platform_name = brand.platform_name
  elif sender.brand is not None:
    platform_name = sender.brand.app_name
  else:
    platform_name = companies.get_branding().app_name
  logo_url = brand.logo_url if brand is not None else None
  try:
    resolved = await signing_logo.resolve_signing_logo(logo_url)
  except Exception as err:
    _warn("logo", company_id, err)
    resolved = None
  logo = signing_logo.mail_logo(logo_url, resolved)
  identity = signing_from_identity(sender, company_name, platform_name)
  return SigningMailIdentity(
    from_name=identity.from_name, from_address=identity.from_address, reply_to=identity.reply_to, platform_name=platform_name, logo=logo
  )
