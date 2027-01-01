"""The params of a staged update_invoice (port of src/lib/pending-operations/schemas/update-invoice.ts): {invoice_id, changes}.

It leaves out customer, currency, document type, number and status, which are structural or the server's: a draft that needs another customer
or currency is recreated. `items` replaces every line; the item shape is the web API's, so the surfaces cannot drift.
"""

from typing import Annotated

from pydantic import ConfigDict

from api.common.api_schemas.enums import InvoiceQrModeSchema
from api.common.api_schemas.invoices import CreateInvoiceItemSchema
from api.common.zod import OMIT, RefineCtx, ZodModel, ZString, max_len, min_len, regex, uuid, zod_refine
from api.dimensions.service import DimensionsBagSchema
from api.invoices.delivery_address import InvoiceDeliveryAddressSchema

type _IsoDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Expected YYYY-MM-DD")]


class InvoiceChangesSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  notes: ZString = OMIT
  invoice_date: _IsoDate = OMIT
  due_date: _IsoDate = OMIT
  delivery_date: _IsoDate | None = OMIT
  your_reference: ZString = OMIT
  our_reference: ZString = OMIT
  # Fakturamärkning: what the buyer asks for, apart from your_reference.
  invoice_marking: Annotated[ZString, max_len(200)] = OMIT
  # Leveransadress (crm#1547); null or {} clears it.
  delivery_address: InvoiceDeliveryAddressSchema | None = OMIT
  # Null: back to the company's invoice_qr_mode.
  qr_mode: InvoiceQrModeSchema | None = OMIT
  items: Annotated[list[CreateInvoiceItemSchema], min_len(1, "At least one item is required")] = OMIT
  # Replaces the whole bag; {} clears all tags.
  default_dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _changes_something(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("At least one invoice field must be supplied")
    ctx.done()


class UpdateInvoiceParamsSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  invoice_id: Annotated[ZString, uuid()]
  changes: InvoiceChangesSchema
