"""The params of a staged create_dimension_value (port of src/lib/pending-operations/schemas/dimension-value.ts), for the staging tool and the
commit. The code is the strict Fortnox charset, tighter than the database CHECK and DimensionsBagSchema: legacy free-text codes survive on
lines, but a code an agent mints stays portable."""

import re
from typing import Annotated, Any

from pydantic import BeforeValidator, ConfigDict

from api.common.zod import OMIT, RefineCtx, ZNumber, ZodModel, ZString, gte, int_check, js_trim, max_len, min_len, regex, trim, zod_refine


def _digits(value: Any) -> Any:
  return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]+", value) else value


def _blank_is_absent(value: Any) -> Any:
  """optString: trimmed, with an empty text and null read as absent."""
  return (js_trim(value) or None) if isinstance(value, str) else value


type _StartDate = Annotated[Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "start_date must be ISO yyyy-MM-dd")] | None, BeforeValidator(_blank_is_absent)]
type _EndDate = Annotated[Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "end_date must be ISO yyyy-MM-dd")] | None, BeforeValidator(_blank_is_absent)]


class CreateDimensionValueParamsSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  sie_dim_no: Annotated[
    ZNumber,
    int_check("sie_dim_no must be an integer SIE dimension number"),
    gte(1, "sie_dim_no must be ≥ 1 (1 = kostnadsställe, 6 = projekt)"),
    BeforeValidator(_digits),
  ]
  code: Annotated[ZString, trim(), regex(r"^[A-Za-z0-9ÅÄÖåäö_+\-]{1,20}$", "Koden får bara innehålla bokstäver (A-Ö), siffror, _, + och - (max 20 tecken)")]
  name: Annotated[ZString, trim(), min_len(1, "name is required"), max_len(120)]
  start_date: _StartDate = OMIT
  end_date: _EndDate = OMIT

  @zod_refine
  def _ends_after_it_starts(self) -> None:
    ctx = RefineCtx()
    if self.start_date and self.end_date and self.end_date < self.start_date:
      ctx.add("Slutdatum får inte vara före startdatum", ["end_date"])
    ctx.done()
