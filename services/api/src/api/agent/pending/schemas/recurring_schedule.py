"""The params of a staged create_recurring_schedule or update_recurring_schedule (port of
src/lib/pending-operations/schemas/recurring-schedule.ts). The staging tool and the commit both validate with them; the field rules are the
dashboard routes' own (api.common.api_schemas.invoices), strict here."""

from typing import Annotated

from pydantic import ConfigDict

from api.common.api_schemas.invoices import (
  CreateRecurringScheduleObjectSchema,
  UpdateRecurringScheduleObjectSchema,
  refine_create_recurring_schedule,
  refine_update_recurring_schedule,
)
from api.common.zod import RefineCtx, ZodModel, ZString, uuid, zod_refine


class CreateRecurringScheduleParamsSchema(CreateRecurringScheduleObjectSchema):
  model_config = ConfigDict(extra="forbid")

  @zod_refine
  def _refine(self) -> None:
    ctx = RefineCtx()
    refine_create_recurring_schedule(self, ctx)
    ctx.done()


class RecurringScheduleChangesSchema(UpdateRecurringScheduleObjectSchema):
  model_config = ConfigDict(extra="forbid")

  @zod_refine
  def _refine(self) -> None:
    ctx = RefineCtx()
    refine_update_recurring_schedule(self, ctx)
    if not self.model_fields_set:
      ctx.add("At least one schedule field must be supplied")
    ctx.done()


class UpdateRecurringScheduleParamsSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  schedule_id: Annotated[ZString, uuid()]
  changes: RecurringScheduleChangesSchema
