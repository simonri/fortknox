"""The confirmation mail a BankID signup sends to the typed address (src/extensions/general/tic/lib/bankid-confirmation-mail.ts).

Ported by company_lookup.api.02 part 2. Under Auth0 the link must verify the address there (an email-verification ticket for `sub`): the
TS magic link's token_hash has no counterpart (FOLLOWUPS, BankID signup)."""

from dataclasses import dataclass
from typing import Literal

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class BankIdConfirmationMail:
  """What became of the mail; `step` names what failed."""

  ok: bool
  step: Literal["resolve_origin", "generate_link", "send"] | None = None
  message: str | None = None


async def send_bankid_signup_confirmation(*, sub: str, email: str, host: str) -> BankIdConfirmationMail:
  """Mail the account behind `sub` the link that proves `email` (trimmed, lower-cased), in the brand of `host` (the forwarded host, '' when
  unknown). The link never reaches the browser."""
  raise PortStub("src/extensions/general/tic/lib/bankid-confirmation-mail.ts:sendBankIdSignupConfirmation")
