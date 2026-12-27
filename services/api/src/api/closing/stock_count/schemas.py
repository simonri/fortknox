"""The bodies of the stock count's doors (src/lib/bokslut/stock-count/schemas.ts)."""

from typing import Annotated

from pydantic import ConfigDict, Field

from api.closing.stock_count.valuation import STOCK_CATEGORIES
from api.common.api_schemas._shared import one_of
from api.common.invariants.zod import IsoDateSchema
from api.common.zod import ZMoney, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, trim, uuid
from api.common.zod import email as zod_email

# At most this many rows on one list (the PDF and the booking stay quick).
STOCK_COUNT_MAX_ROWS = 5000


class StockCountRowSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1), max_len(300)] = Field(description="What the item is, as the list names it.")
  article_id: Annotated[ZString, uuid()] | None = Field(None, description="The article (artikelregister) it is, when it is one.")
  category: Annotated[str, one_of(STOCK_CATEGORIES, 'Invalid option: expected one of "' + '"|"'.join(STOCK_CATEGORIES) + '"', "invalid_value")] = Field(
    "goods_for_resale",
    description="The kind of stock: raw_materials, supplies, work_in_progress, finished_goods or goods_for_resale (default).",
  )
  unit: Annotated[ZString, trim(), max_len(20)] | None = Field(None, description="Unit, e.g. st, kg.")
  quantity: Annotated[ZNumber, gte(0), lte(1_000_000_000)] = Field(description="The counted quantity.")
  unit_cost: Annotated[ZMoney, gte(0), lte(1_000_000_000)] = Field(description="Cost per unit (anskaffningsvärde, SEK, excl. VAT).")
  write_down_percent: Annotated[ZNumber, gte(0), lte(100)] = Field(
    0, description="Write-down to net realisable value in percent of cost (inkurans), 0 when none."
  )


class SaveStockCountSchema(ZodModel):
  """A new or changed draft count: its dates, notes and every row (the rows replace the old ones)."""

  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: Annotated[ZString, uuid()] = Field(description="The fiscal year whose balansdag the count is for.")
  count_date: IsoDateSchema = Field(description="The day the stock was counted.")
  roll_forward_note: Annotated[ZString, trim(), max_len(4000)] | None = Field(
    None, description="Required when count_date is not balansdagen: how the count was rolled forward to it (LIV 1 §)."
  )
  note: Annotated[ZString, trim(), max_len(2000)] | None = None
  rows: Annotated[list[StockCountRowSchema], max_len(STOCK_COUNT_MAX_ROWS)]


class SignStockCountSchema(ZodModel):
  """Signed by hand: the name and day on the paper list, optionally with its scan."""

  signer_name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  signed_on: IsoDateSchema


class BankIdStockCountSchema(ZodModel):
  signer_name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  email: Annotated[ZString, trim(), zod_email(), max_len(254)] | None = None
