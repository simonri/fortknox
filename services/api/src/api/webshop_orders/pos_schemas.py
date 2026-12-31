"""Request contracts of the dashboard's POS sales routes (port of src/lib/pos-sales/schemas.ts; the operations declare their own,
the same rules). Dates are real calendar dates: a typed 2026-13-45 is a 400 here, not a database error."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.api_schemas._shared import SaneIsoDate, Uuid
from api.common.zod import OMIT, ZBool, ZCoerceInt, ZodModel, ZString, gte, lte, max_len, min_len, regex, trim
from api.webshop_orders.pos_settings import PosSalesSettingsPatchSchema

type _Ref = Annotated[ZString, trim(), min_len(1), max_len(64)]


class PosConnectBodySchema(ZodModel):
  provider: _Ref
  venue_ref: _Ref
  sync_from: SaneIsoDate = OMIT


class PosSettingsBodySchema(ZodModel):
  settings: PosSalesSettingsPatchSchema


class PosDaysQuerySchema(ZodModel):
  from_: SaneIsoDate = Field(default=OMIT, alias="from")
  to: SaneIsoDate = OMIT
  status: Literal["ready", "needs_review", "empty", "booked"] = OMIT
  connection_id: Uuid = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


class PosBookBodySchema(ZodModel):
  acknowledge_issues: ZBool = OMIT
  expected_raw_sha256: Annotated[ZString, regex("^[0-9a-f]{64}$")] = OMIT


class PosFetchBodySchema(ZodModel):
  connection_id: Uuid = OMIT
  business_dates: Annotated[list[SaneIsoDate], min_len(1), max_len(6)] = OMIT


class PosClearingBalanceQuerySchema(ZodModel):
  as_of: SaneIsoDate = OMIT
