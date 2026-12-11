"""The company logo as the signing mails and the Signeringsbevis page draw it (src/lib/signing/logo.ts).

Typed stub (RULINGS 1): the SigningLogo and MailLogo shapes, the functions PortStubs. Needed by platform.api.09
(api.mailer.signing_mail_layout, signing_mail_sender); corporate.api.07 ports the file.
"""

from dataclasses import dataclass

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class SigningLogo:
  # A PNG data URL the PDF draws.
  data_url: str
  # Intrinsic size of that PNG, in pixels.
  width: int
  height: int


@dataclass(frozen=True, slots=True)
class MailLogo:
  # The stored, absolute https URL.
  src: str
  # Display size in CSS pixels, the logo's own aspect ratio kept.
  width: int
  height: int


async def resolve_signing_logo(logo_url: str | None) -> SigningLogo | None:
  raise PortStub("src/lib/signing/logo.ts:resolveSigningLogo")


def mail_logo(logo_url: str | None, logo: SigningLogo | None) -> MailLogo | None:
  raise PortStub("src/lib/signing/logo.ts:mailLogo")


def company_initials(name: str) -> str:
  raise PortStub("src/lib/signing/logo.ts:companyInitials")
