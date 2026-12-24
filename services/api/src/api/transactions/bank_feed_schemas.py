"""The request bodies of the Open Payments bank feed routes (the zod schemas inside src/app/api/bank/open-payments/** and
src/app/api/koppla/**, banking.api.10)."""

from typing import Annotated, Any, Literal

from starlette.requests import Request

from api.common.api_schemas._shared import Uuid
from api.common.js_json import json_parse
from api.common.zod import ZBool, ZodModel, ZString, email, js_trim, max_len, min_len, regex, safe_parse

BIC_PATTERN = r"^[A-Z0-9]{8}([A-Z0-9]{3})?$"

type Bic = Annotated[ZString, regex(BIC_PATTERN)]
type SigningMethod = Literal["same_device", "qr", "redirect"]
type ReturnSurface = Literal["connections", "banking", "onboarding"]
type PersonalNumber = Annotated[ZString, max_len(20)]
type PsuAuthoriserId = Annotated[ZString, max_len(100)]


class StartConsentSchema(ZodModel):
  """`method`: BankID in our screen (same_device, qr) or on the bank's own page (redirect, which needs return_to).
  `personal_number`: the signer's, when they have none on file; never stored. `psu_authoriser_id`: Nordea Corporate
  Netbank, the signer's own logon id; sent with a Nordea signing only, never stored. `replace_connection_id`: switch
  mode, the Enable Banking connection this one replaces at account selection. `return_to`: the entry point the browser
  comes back to after signing at the bank; the origin is the one this request came to."""

  bic: Bic
  affiliated_aspsp_id: Annotated[ZString, min_len(1), max_len(64)] | None = None
  account_context: Literal["corporate", "private"] | None = None
  method: SigningMethod
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None
  replace_connection_id: Uuid | None = None
  return_to: ReturnSurface | None = None


class SignatoryStartConsentSchema(ZodModel):
  """On the signatory link: the personnummer is always typed, and the link names what is replaced."""

  bic: Bic
  affiliated_aspsp_id: Annotated[ZString, min_len(1), max_len(64)] | None = None
  account_context: Literal["corporate", "private"] | None = None
  method: SigningMethod
  personal_number: Annotated[ZString, min_len(10), max_len(20)]
  psu_authoriser_id: PsuAuthoriserId | None = None


class PollConsentSchema(ZodModel):
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None


class RestartConsentSchema(ZodModel):
  method: SigningMethod | None = None
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None
  return_to: ReturnSurface | None = None


class SignatoryRestartConsentSchema(ZodModel):
  method: SigningMethod | None = None
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None


class SignatorySyncSchema(ZodModel):
  personal_number: PersonalNumber | None = None


class _SelectedAccount(ZodModel):
  """`ledger_account`: a BAS 19xx account; null for an unselected account, or to let the allocator choose."""

  uid: Annotated[ZString, min_len(1)]
  enabled: ZBool
  ledger_account: Annotated[ZString, regex(r"^19\d{2}$")] | None = None


class SignatorySelectAccountsSchema(ZodModel):
  accounts: Annotated[list[_SelectedAccount], min_len(1), max_len(100)]
  method: SigningMethod | None = None
  personal_number: PersonalNumber | None = None


class SelectAccountsSchema(SignatorySelectAccountsSchema):
  """Svea's second consent may sign on the bank's page: `return_to` is the entry point to come back to, as on start."""

  return_to: ReturnSurface | None = None


class InviteSchema(ZodModel):
  """`replace_connection_id`: the connection the new one takes over from (an Enable Banking row for a switch, an Open
  Payments row for a renewal). `bank_name`: the bank as the sender's screen names it, for the mail only."""

  bic: Bic | None = None
  replace_connection_id: Uuid | None = None
  offer_payments: ZBool = False
  recipient_email: Annotated[ZString, email(), max_len(254)] | None = None
  bank_name: Annotated[ZString, max_len(100)] | None = None


async def read_optional_body[T: ZodModel](request: Request, schema: type[T]) -> T:
  """readOptionalBody: the parsed body, an empty one when there is none or it is malformed."""
  raw = await request.body()
  empty = schema()
  if not js_trim(raw.decode("utf-8", "replace")):
    return empty
  try:
    parsed: Any = safe_parse(schema, json_parse(raw))
  except (ValueError, RecursionError):
    return empty
  return parsed.data if parsed.success else empty


def selected_accounts(accounts: list[_SelectedAccount]) -> list[dict[str, Any]]:
  """The selection as select_bank_feed_accounts takes it."""
  return [{"uid": a.uid, "enabled": a.enabled, "ledgerAccount": a.ledger_account} for a in accounts]


__all__ = [
  "BIC_PATTERN",
  "InviteSchema",
  "PollConsentSchema",
  "RestartConsentSchema",
  "SelectAccountsSchema",
  "SignatoryRestartConsentSchema",
  "SignatorySelectAccountsSchema",
  "SignatoryStartConsentSchema",
  "SignatorySyncSchema",
  "StartConsentSchema",
  "read_optional_body",
  "selected_accounts",
]
