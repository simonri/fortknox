"""The one build of a staged create_invoice (port of src/lib/pending-operations/build-staged-invoice.ts).

gnubok_create_invoice stages these params and the create_invoice executor writes them. Both run build_staged_invoice on the same params, so
the approval preview and the stored invoice come out of one computation: the shared build_invoice_write_data every other invoice door uses
(web, v1, webshop, sales orders, MCP update_invoice). At staging it is a dry run: the builder only reads.

The params are validated here as well as at staging: a hand-crafted pending_operations row must not reach the write.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import ValidationError, WrapValidator
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.enums import CurrencySchema, InvoiceQrModeSchema
from api.common.api_schemas.invoices import CreateInvoiceItemSchema, refine_quote_fields
from api.common.invariants.zod import IsoDateSchema
from api.common.js_error import UNDEFINED, js_str
from api.common.js_json import js_stringify, to_js_value
from api.common.structured_errors import get_error_entry
from api.common.whatwg_url import url_protocol
from api.common.zod import OMIT, RefineCtx, ZodModel, ZodValidationError, ZString, js_length, js_trim, max_len, min_len, safe_parse, zod_output, zod_refine
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices.build_invoice_write import BuildResult, build_invoice_write_data
from api.invoices.delivery_address import InvoiceDeliveryAddressSchema


def _or_null(value: Any, handler: Any) -> Any:
  """.catch(null)."""
  try:
    return handler(value)
  except ValidationError:
    return None


class CreateInvoiceParamsSchema(ZodModel):
  customer_id: Annotated[ZString, min_len(1)]
  document_type: Literal["invoice", "quote"] = OMIT
  valid_until: IsoDateSchema = OMIT
  # The web API's line schema, so accrual, ROT/RUT and posting-account shapes cannot drift between the surfaces.
  items: Annotated[list[CreateInvoiceItemSchema], min_len(1, "At least one item is required")]
  # Coerced, never refused: a bag that no longer parses is dropped (drift gate).
  default_dimensions: Any = OMIT
  invoice_date: IsoDateSchema
  due_date: IsoDateSchema
  currency: CurrencySchema = "SEK"
  our_reference: ZString | None = None
  your_reference: ZString | None = None
  invoice_marking: Annotated[ZString, max_len(200)] | None = None
  # Leveransadress (crm#1547), validated at staging; null or absent = none.
  delivery_address: InvoiceDeliveryAddressSchema | None = None
  notes: ZString | None = None
  payment_link_url: ZString | None = None
  payment_cash_account_id: ZString | None = None
  # Validated at staging; a hand-crafted unknown mode inherits the company's invoice_qr_mode instead of failing the CHECK.
  qr_mode: Annotated[InvoiceQrModeSchema | None, WrapValidator(_or_null)] = None

  @zod_refine
  def _a_quote_is_valid_until(self) -> None:
    ctx = RefineCtx()
    refine_quote_fields(self.document_type, self.valid_until, ctx)
    ctx.done()


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedInvoiceBuild:
  """`params`, `is_quote` and `build` when ok. Otherwise `validation` (the params do not parse), or the builder's own refusal in `build`
  (its code and details, or its db_error)."""

  ok: bool
  params: dict[str, Any] = field(default_factory=dict)
  is_quote: bool = False
  build: BuildResult | None = None
  validation: ZodValidationError | None = None


def _with_coerced_dimensions(item: Any) -> Any:
  """Dimension bags were resolved against the registry at staging time; a bag that no longer parses is dropped rather than refused."""
  if not isinstance(item, Mapping):
    return item
  kept = {key: value for key, value in item.items() if key != "dimensions"}
  dimensions = coerce_dimensions_bag(item.get("dimensions"))
  return kept if dimensions is None else {**kept, "dimensions": dimensions}


def _https_link_or_none(raw: str | None) -> str | None:
  """Validated https-only at staging (gnubok_create_invoice); re-checked here so a hand-crafted pending operation cannot smuggle a
  non-https link into customer-facing emails and PDFs. Invalid is dropped, never blocks."""
  link = js_trim(raw or "")
  if not link or js_length(link) > 2048:
    return None
  return link if url_protocol(link) == "https:" else None


async def build_staged_invoice(session: AsyncSession, *, company_id: UUID | str, customer: Mapping[str, Any], params: Mapping[str, Any]) -> StagedInvoiceBuild:
  """buildStagedInvoice."""
  raw = dict(params)
  if isinstance(raw.get("items"), list):
    raw["items"] = [_with_coerced_dimensions(item) for item in raw["items"]]
  parsed = safe_parse(CreateInvoiceParamsSchema, raw)
  if parsed.error is not None:
    return StagedInvoiceBuild(ok=False, validation=parsed.error)
  staged: dict[str, Any] = zod_output(parsed.data)
  is_quote = staged.get("document_type") == "quote"

  # Copies: the builder zeroes vat_rate in place for a company that is not VAT-registered, and the staged params must stay what the agent
  # sent.
  items = [dict(item) for item in staged["items"]]

  # The MCP surface carries the ROT/RUT property info per line, the builder reads it per invoice: derive it from the first deduction line,
  # exactly like the update_invoice executor (per-line values still win in the item mapping). The personnummer is never on this surface:
  # the builder falls back to the one on an individual's customer card.
  deduction = next((item for item in items if item.get("line_type") != "text" and item.get("deduction_type")), {})

  stated = {
    "your_reference": staged.get("your_reference"),
    "our_reference": staged.get("our_reference"),
    "invoice_marking": staged.get("invoice_marking"),
    "delivery_address": staged.get("delivery_address"),
    "notes": staged.get("notes"),
    "payment_link_url": _https_link_or_none(staged.get("payment_link_url")),
    "deduction_housing_designation": deduction.get("housing_designation"),
    "deduction_apartment_number": deduction.get("apartment_number"),
    "deduction_brf_org_number": deduction.get("brf_org_number"),
  }
  input_ = {
    "customer_id": staged["customer_id"],
    "invoice_date": staged["invoice_date"],
    "due_date": staged["due_date"],
    "valid_until": staged.get("valid_until") if is_quote else None,
    "currency": staged["currency"],
    # Only what was staged, so an invoice without a delivery address never names the column.
    **{key: value for key, value in stated.items() if value is not None},
    # A new invoice has no stored choice to leave alone: absent inherits.
    "qr_mode": staged.get("qr_mode"),
    "default_dimensions": coerce_dimensions_bag(staged.get("default_dimensions")) or {},
    "items": items,
  }

  build = await build_invoice_write_data(session, company_id=company_id, customer=customer, document_type="quote" if is_quote else "invoice", input_=input_)
  if not build.ok:
    return StagedInvoiceBuild(ok=False, build=build)
  return StagedInvoiceBuild(ok=True, params=staged, is_quote=is_quote, build=build)


def describe_invoice_build_refusal(code: str, details: Mapping[str, Any] | None = None) -> str:
  """describeInvoiceBuildRefusal: English text for a builder refusal on the MCP surface, naming what the registry sentence cannot (which
  rate, which account). message_sv comes from the registry through the error code."""
  if details is not None:

    def told(key: str) -> str:
      return js_str(details.get(key, UNDEFINED))

    if code == "INVOICE_CREATE_VAT_RULE_VIOLATION":
      allowed = details.get("allowedRates")
      rates = ", ".join(f"{js_str(rate)}%" for rate in (allowed if isinstance(allowed, list) else []))
      return f'VAT rate {told("attemptedRate")}% is not allowed for customer type "{told("customerType")}". Allowed rates: {rates}'
    if code == "INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT":
      return (
        f"revenue_account {told('account')} is a balance-sheet (class 1-2) or interest account and cannot take a {told('vatRate')}% VAT line: "
        + "the sale would be missing from ruta 05. Use a 3xxx revenue account, or vat_rate 0 for a refundable deposit or an outlay (utlägg)."
      )
  entry = get_error_entry(code)
  listed = (details or {}).get("errors")
  errors = [js_str(error) for error in listed] if isinstance(listed, list) else []
  rest = f" Details: {js_stringify(to_js_value(dict(details)))}" if details is not None and not errors else ""
  # The personnummer has no field on this surface (it never crosses MCP in plaintext): say where it comes from, or the agent invents a key
  # for it. A claim on a quote is refused for the document, not for the personnummer.
  hint = None
  if code == "INVOICE_CREATE_ROT_RUT_VALIDATION":
    hint = (
      "Create the document with deduction_type null on every line and set the deduction on an invoice instead (gnubok_convert_invoice turns a "
      + "quote or proforma into an invoice draft; a delivery note cannot be converted)."
      if (details or {}).get("reason") == "document_type"
      else "The personnummer cannot be passed through MCP: it is read from the customer card of an individual customer, so add it there first."
    )
  return " ".join(part for part in (f"{code}.", entry.message_en if entry else None, *errors, hint) if part) + rest
