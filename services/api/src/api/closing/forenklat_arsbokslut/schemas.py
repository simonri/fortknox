"""The PATCH body of the förenklat årsbokslut's inputs (src/lib/bokslut/forenklat-arsbokslut/schemas.ts)."""

from typing import Annotated

from pydantic import ConfigDict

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
