"""The request bodies of the bank payment routes (the zod schemas inside src/app/api/payments/** and src/app/api/betala/**,
banking.api.10)."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.api_schemas._shared import Uuid
from api.common.zod import OMIT, ZBool, ZInt, ZMoney, ZodModel, ZString, email, gt, gte, lte, max_len, min_len, regex
from api.transactions.payments.order_signing_links import SIGNING_LINK_NOTE_MAX
from api.transactions.payments.order_skattekonto_sources import SkattekontoSourceFields

# zod's z.iso.date(): a calendar day that exists.
_ISO_DAY = (
  r"^(?:(?:\d\d[2468][048]|\d\d[13579][26]|\d\d0[48]|[02468][048]00|[13579][26]00)-02-29"
  + r"|\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\d|30)|(?:02)-(?:0[1-9]|1\d|2[0-8])))$"
)
type IsoDay = Annotated[ZString, regex(_ISO_DAY, "Invalid ISO date")]
type OrderIds = Annotated[list[Uuid], min_len(1), max_len(100)]
type PersonalNumber = Annotated[ZString, max_len(20)]
type PsuAuthoriserId = Annotated[ZString, max_len(100)]


class AllowanceRequestSchema(ZodModel):
  monthly_payments_wanted: Annotated[ZInt, gte(1), lte(10000), Field(description="Payments a month the company needs.")]
  message: Annotated[ZString, max_len(2000)] | None = None


class CreditorLookupProbeSchema(ZodModel):
  giro: ZString = OMIT


class PreparePaymentOrdersSchema(ZodModel):
  supplier_invoice_ids: Annotated[list[Uuid], min_len(1), max_len(100)]
  cash_account_id: Uuid
  execution_date: IsoDay | None = None
  use_stated_payee_for: Annotated[list[Uuid], max_len(100)] = OMIT
  dry_run: Annotated[
    ZBool, Field(description="Every rule runs and the lines that would be created are answered; nothing is written. The dialog's preview.")
  ] = OMIT


class ApprovePaymentOrdersSchema(ZodModel):
  order_ids: OrderIds
  confirmed_payee_invoice_ids: Annotated[
    list[Uuid],
    max_len(100),
    Field(
      description=(
        "The invoices whose account a person checked: required for every order to an account that is new for the supplier or differs "
        + "from the supplier card."
      )
    ),
  ] = OMIT


class UnapprovePaymentOrdersSchema(ZodModel):
  order_ids: OrderIds


class CancelPaymentOrderSchema(ZodModel):
  release_unsigned: ZBool = OMIT


class NotAtBankSchema(ZodModel):
  """The payment never reached the bank, or the bank no longer has it."""

  resolution: Literal["not_at_bank"]


class PaidSchema(ZodModel):
  """The bank paid it: the payment row on the invoice that booked the debit."""

  resolution: Literal["paid"]
  supplier_invoice_payment_id: Uuid


type ResolvePaymentOrderSchema = Annotated[NotAtBankSchema | PaidSchema, Field(discriminator="resolution")]


class _SkattekontoOrderFields(ZodModel):
  cash_account_id: Uuid
  amount: Annotated[ZMoney, gt(0)] | None = Field(None, description="Kronor and öre; omitted, it is what the declaration (source) or the next charge asks for.")
  execution_date: IsoDay | None = None
  dry_run: Annotated[
    ZBool, Field(description="Every rule runs and the payment that would be created is answered; nothing is written. The dialog's preview.")
  ] = OMIT


class PrepareSkattekontoSchema(SkattekontoSourceFields, _SkattekontoOrderFields):
  """The order's own fields, then the source's, as in the TS: a pydantic model takes the last base's fields first, and
  the order is the one the refusal names them in."""


class IssueSigningLinkSchema(ZodModel):
  order_ids: OrderIds
  recipient_email: Annotated[ZString, email(), max_len(254)] | None = None
  note: Annotated[ZString, max_len(SIGNING_LINK_NOTE_MAX)] | None = None


class SigningPollSchema(ZodModel):
  """`personal_number`: the signer's, when they have no BankID login on file. `psu_authoriser_id`: Nordea Corporate
  Netbank, the signer's own logon id; sent with a Nordea signing only. Neither is ever stored."""

  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None


class SigningMethodSchema(ZodModel):
  """`method`: BankID in our screen (same_device, qr) or on the bank's own page (redirect); a bank that signs only there
  gets redirect whatever is asked. The other two are SigningPollSchema's, in the TS's order."""

  method: Literal["same_device", "qr", "redirect"]
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None


class StartSigningSchema(ZodModel):
  """The fields of SigningMethodSchema after the orders, in the TS's order."""

  order_ids: OrderIds
  method: Literal["same_device", "qr", "redirect"]
  personal_number: PersonalNumber | None = None
  psu_authoriser_id: PsuAuthoriserId | None = None


class StartVerificationSchema(ZodModel):
  """`handoff`: the link goes to a firmatecknare (mailed or copied for them), not to the person at the screen."""

  handoff: ZBool = OMIT
