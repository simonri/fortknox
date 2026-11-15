"""Customer and supplier schemas of lib/api/schemas.ts."""

from typing import Annotated, Literal

from pydantic import AfterValidator, model_validator

from api.common.api_schemas._shared import UNDEFINED, AccountNumber, InvoiceEmailAddressList, empty_as_null, empty_as_undefined, set_field
from api.common.api_schemas.enums import CurrencySchema, CustomerTypeSchema, SupplierTypeSchema
from api.common.invariants.org_number import org_number_key
from api.common.zod import OMIT, RefineCtx, ZInt, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, regex, transform, trim, zod_issue, zod_refine
from api.common.zod import email as email_format
from api.customers.service import (
  PERSONAL_NUMBER_INPUT_RE,
  is_personal_number_org_number_disallowed,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
  personal_number_digits,
)
from api.invoices.service import MAX_INVOICE_EMAIL_COPY_RECIPIENTS
from api.vat.service import COUNTRY_CONSISTENCY_MESSAGES, check_country_consistency, default_country_for_party, normalize_country_code


def _country_code(value: str) -> str:
  code = normalize_country_code(value)
  if not code:
    raise zod_issue("custom", f'country "{value}" is not an ISO 3166-1 alpha-2 code or a known country name. Use a code such as SE, DE or NO.')
  return code


# ISO 3166-1 alpha-2 country on customers and suppliers: a code in any case, EL, or a Swedish/English country name is
# normalised to the uppercase code; '' reads as not supplied.
type CountryCodeSchema = Annotated[ZString, AfterValidator(_country_code), empty_as_undefined()]

type _Language = Literal["sv", "en"]
type _PaymentTerms = Annotated[ZInt, gte(0), lte(365)]

_COPY_RECIPIENTS_MESSAGE = f"At most {MAX_INVOICE_EMAIL_COPY_RECIPIENTS} customer invoice copy recipients are allowed in total"


def _too_many_copies(cc: list[str] | None, bcc: list[str] | None) -> bool:
  return len(cc or []) + len(bcc or []) > MAX_INVOICE_EMAIL_COPY_RECIPIENTS


class CreateCustomerSchema(ZodModel):
  name: Annotated[ZString, min_len(1, "Customer name is required")]
  customer_type: CustomerTypeSchema
  # Kundnummer shown on invoices; '' and null both clear it (routes normalize '' to null).
  customer_number: Annotated[ZString, trim(), max_len(32, "Customer number must be 32 characters or fewer")] | None = None
  contact_person: Annotated[ZString, trim(), max_len(200)] | None = None
  email: Annotated[ZString, email_format("Invalid email address")] = OMIT
  phone: ZString = OMIT
  invoice_email_cc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_bcc_addresses: InvoiceEmailAddressList | None = None
  address_line1: ZString = OMIT
  address_line2: ZString = OMIT
  postal_code: ZString = OMIT
  city: ZString = OMIT
  country: CountryCodeSchema = OMIT
  org_number: ZString = OMIT
  vat_number: ZString = OMIT
  personal_number: Annotated[ZString, regex(r"^(\d{6}|\d{8})[-+]?\d{4}$", "Invalid personal number")] | None = None
  language: _Language = OMIT
  # Whole days 0-365; 0 = betalning direkt / vid mottagande (issue #2070).
  default_payment_terms: _PaymentTerms = OMIT
  notes: ZString = OMIT

  @zod_refine
  def _refine(self) -> None:
    ctx = RefineCtx()
    if self.personal_number and self.customer_type != "individual":
      ctx.add("Personal number is only allowed for individual customers", ["personal_number"])
    # Country vs customer type vs VAT prefix (#2025).
    effective_country = self.country if self.country is not None else default_country_for_party(self.customer_type, self.vat_number)
    if not effective_country:
      ctx.add(
        "country is required for an EU business unless vat_number carries an EU country prefix (e.g. DE811234567)"
        if self.customer_type == "eu_business"
        else "country is required for a non-EU business",
        ["country"],
      )
    else:
      issue = check_country_consistency(party_type=self.customer_type, country=effective_country, vat_number=self.vat_number)
      if issue:
        ctx.add(COUNTRY_CONSISTENCY_MESSAGES[issue]["en"], ["country"])
    if is_personal_number_org_number_disallowed(self.customer_type, self.org_number):
      ctx.add(
        "org_number looks like a Swedish personal identity number (personnummer), which a foreign "
        + 'business cannot have. Use customer_type "swedish_business" for a Swedish enskild firma, or '
        + '"individual" with the number passed as personal_number for a private person.',
        ["org_number"],
      )
    if (
      self.personal_number
      and org_number_holds_personal_number(self.customer_type, self.org_number)
      and personal_number_digits(self.org_number) != personal_number_digits(self.personal_number)
    ):
      ctx.add(
        "org_number looks like a Swedish personal identity number (personnummer) and differs from "
        + "personal_number. An individual customer keeps its personnummer in personal_number; leave org_number empty.",
        ["org_number"],
      )
    if _too_many_copies(self.invoice_email_cc_addresses, self.invoice_email_bcc_addresses):
      ctx.add(_COPY_RECIPIENTS_MESSAGE, ["invoice_email_cc_addresses"])
    ctx.done()

  @model_validator(mode="after")
  def _transform(self) -> "CreateCustomerSchema":
    # .transform: the resolved country, and an individual's personnummer submitted as org_number moved into
    # personal_number. Runs on a valid object only (after the refinement), as Zod's pipe does.
    set_field(self, "country", self.country if self.country is not None else default_country_for_party(self.customer_type, self.vat_number) or "SE")
    if org_number_holds_personal_number(self.customer_type, self.org_number):
      rerouted = self.personal_number or normalize_rerouted_personal_number(self.org_number)  # type: ignore[arg-type]
      set_field(self, "org_number", UNDEFINED)
      set_field(self, "personal_number", rerouted)
    return self


class UpdateCustomerSchema(ZodModel):
  name: Annotated[ZString, min_len(1, "Customer name is required")] = OMIT
  customer_type: CustomerTypeSchema = OMIT
  customer_number: Annotated[ZString, trim(), max_len(32)] | None = None
  contact_person: Annotated[ZString, trim(), max_len(200)] | None = None
  email: Annotated[ZString, email_format("Invalid email address")] = OMIT
  phone: ZString = OMIT
  invoice_email_cc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_bcc_addresses: InvoiceEmailAddressList | None = None
  address_line1: ZString = OMIT
  address_line2: ZString = OMIT
  postal_code: ZString = OMIT
  city: ZString = OMIT
  country: CountryCodeSchema = OMIT
  org_number: ZString = OMIT
  vat_number: ZString = OMIT
  # Plaintext personnummer, or either masked form a read path returns ('********-1234' / '********-????'): the
  # route reads a mask as "leave the stored value alone".
  personal_number: Annotated[ZString, regex(PERSONAL_NUMBER_INPUT_RE, "Invalid personal number")] | None = None
  language: _Language = OMIT
  default_payment_terms: _PaymentTerms = OMIT
  notes: ZString = OMIT

  @zod_refine
  def _refine(self) -> "UpdateCustomerSchema":
    ctx = RefineCtx()
    if _too_many_copies(self.invoice_email_cc_addresses, self.invoice_email_bcc_addresses):
      ctx.add(_COPY_RECIPIENTS_MESSAGE, ["invoice_email_cc_addresses"])
    ctx.done()
    return self


def _supplier_org_number(value: str) -> str:
  """suppliers.org_number is stored as the 10-digit key (#2391); a foreign or unrecognised value as typed."""
  return org_number_key(value) or js_trim(value)


type _SupplierEmail = Annotated[ZString, email_format("Invalid email address")]


class CreateSupplierSchema(ZodModel):
  name: Annotated[ZString, min_len(1, "Supplier name is required")]
  supplier_type: SupplierTypeSchema
  email: Annotated[_SupplierEmail, empty_as_undefined()] = OMIT
  phone: ZString = OMIT
  address_line1: ZString = OMIT
  address_line2: ZString = OMIT
  postal_code: ZString = OMIT
  city: ZString = OMIT
  country: CountryCodeSchema = OMIT
  org_number: Annotated[ZString, transform(_supplier_org_number)] = OMIT
  vat_number: ZString = OMIT
  bankgiro: ZString = OMIT
  plusgiro: ZString = OMIT
  bank_account: ZString = OMIT
  iban: ZString = OMIT
  bic: ZString = OMIT
  clearing_number: ZString = OMIT
  account_number: ZString = OMIT
  default_expense_account: Annotated[AccountNumber, empty_as_undefined()] = OMIT
  default_payment_terms: _PaymentTerms = OMIT
  default_currency: CurrencySchema | None = None
  notes: ZString = OMIT


class UpdateSupplierSchema(ZodModel):
  """CreateSupplierSchema.partial(), where a cleared email or default_expense_account ('') becomes null."""

  name: Annotated[ZString, min_len(1, "Supplier name is required")] = OMIT
  supplier_type: SupplierTypeSchema = OMIT
  email: Annotated[_SupplierEmail | None, empty_as_null()] = OMIT
  phone: ZString = OMIT
  address_line1: ZString = OMIT
  address_line2: ZString = OMIT
  postal_code: ZString = OMIT
  city: ZString = OMIT
  country: CountryCodeSchema = OMIT
  org_number: Annotated[ZString, transform(_supplier_org_number)] = OMIT
  vat_number: ZString = OMIT
  bankgiro: ZString = OMIT
  plusgiro: ZString = OMIT
  bank_account: ZString = OMIT
  iban: ZString = OMIT
  bic: ZString = OMIT
  clearing_number: ZString = OMIT
  account_number: ZString = OMIT
  default_expense_account: Annotated[AccountNumber | None, empty_as_null()] = OMIT
  default_payment_terms: _PaymentTerms = OMIT
  default_currency: CurrencySchema | None = None
  notes: ZString = OMIT
