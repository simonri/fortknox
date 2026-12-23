"""The förenklat årsbokslut (BFNAR 2010:1) of a räkenskapsår (src/lib/bokslut/forenklat-arsbokslut/service.ts and
schemas.ts).

Stub (PLAN 4.10) for the forenklat-arsbokslut routes of bookkeeping.api.13: the closing module ports the files. The
PATCH body is an owner-value stub (RULINGS ruling 1), pinned to schemas.ts by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub and answers an
OperationOutcome on an OperationContext.
"""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import ConfigDict

from api.common.port_stub import PortStub
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, ZString, max_len, min_len, trim, zod_refine


class ForenklatArsbokslutSignatorySchema(ZodModel):
  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  role: Annotated[ZString, trim(), max_len(100)] | None = None


class ForenklatArsbokslutInputsUpdateSchema(ZodModel):
  """PATCH body for the inputs. Every field is optional; at least one must be present. The limits mirror the table's
  CHECKs. eligibility_confirmed true confirms the BFL 6 kap. 3 § conditions in the caller's name; false withdraws the
  confirmation."""

  model_config = ConfigDict(extra="forbid")

  eligibility_confirmed: ZBool = OMIT
  notes: Annotated[ZString, max_len(10_000)] | None = None
  signatories: Annotated[list[ForenklatArsbokslutSignatorySchema], max_len(30)] = OMIT

  @zod_refine
  def _something_to_update(self) -> "ForenklatArsbokslutInputsUpdateSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("Nothing to update")
    ctx.done()
    return self


@dataclass(frozen=True, slots=True)
class ForenklatArsbokslutFile:
  """getForenklatArsbokslutPdfFile's data."""

  bytes: bytes
  filename: str
  content_type: str


async def get_forenklat_arsbokslut(ctx: Any, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/forenklat-arsbokslut/service.ts:getForenklatArsbokslut")


async def update_forenklat_arsbokslut_inputs(ctx: Any, fiscal_period_id: str, input_: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/forenklat-arsbokslut/service.ts:updateForenklatArsbokslutInputs")


async def get_forenklat_arsbokslut_pdf_file(ctx: Any, fiscal_period_id: str) -> Any:
  """getForenklatArsbokslutPdfFile: an outcome whose data is a ForenklatArsbokslutFile."""
  raise PortStub("src/lib/bokslut/forenklat-arsbokslut/service.ts:getForenklatArsbokslutPdfFile")
