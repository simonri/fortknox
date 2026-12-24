"""The request bodies of the attest doors (purchasing.api.07): the Zod objects their routes declare inline, and the two
the policy page shares with the agent operations, AttestPolicyInput and AttestSubstituteInput of
src/lib/operations/supplier-invoice-attest.ts (that file is agent.api.23's; its operations take these)."""

from typing import Annotated, Literal

from pydantic import ConfigDict

from api.common.api_schemas._shared import SaneIsoDate, Uuid
from api.common.dates import days_between_iso
from api.common.zod import OMIT, RefineCtx, ZBool, ZMoney, ZodModel, ZString, gte, lte, max_len, min_len, regex, trim, zod_refine
from api.supplier_invoices.attest_batches import ATTEST_BATCH_MAX_INVOICES
from api.supplier_invoices.attest_policy import ATTEST_COMMENT_MAX, ATTEST_MAX_ATTESTERS, ATTEST_MAX_PROJECTS, ATTEST_SUBSTITUTE_MAX_DAYS

LIMIT_SEK_MAX = 999_999_999_999


class AttestLimitInput(ZodModel):
  user_id: Uuid
  max_amount_sek: Annotated[ZMoney, gte(0.01), lte(LIMIT_SEK_MAX)] | None


class AttestProjectInput(ZodModel):
  project: Annotated[ZString, trim(), min_len(1), max_len(40), regex(r'^[^"{}]+$')]
  attesters: Annotated[list[Uuid], min_len(1), max_len(ATTEST_MAX_ATTESTERS)]


class AttestPolicyInput(ZodModel):
  enabled: ZBool
  threshold_amount: Annotated[ZMoney, gte(0), lte(1e12)] | None
  mode: Literal["any", "all"]
  attesters: Annotated[list[Uuid], max_len(ATTEST_MAX_ATTESTERS)]
  preparer_may_attest: ZBool = False
  two_step_from_sek: Annotated[ZMoney, gte(0), lte(LIMIT_SEK_MAX)] | None = None
  limits: Annotated[list[AttestLimitInput], max_len(ATTEST_MAX_ATTESTERS)] = OMIT
  pre_attesters: Annotated[list[Uuid], max_len(ATTEST_MAX_ATTESTERS)] = OMIT
  project_attesters: Annotated[list[AttestProjectInput], max_len(ATTEST_MAX_PROJECTS)] = OMIT


class AttestSubstituteInput(ZodModel):
  user_id: Uuid
  substitute_user_id: Uuid
  starts_on: SaneIsoDate
  ends_on: SaneIsoDate

  @zod_refine
  def _refine(self) -> "AttestSubstituteInput":
    ctx = RefineCtx()
    if self.user_id == self.substitute_user_id:
      ctx.add("Ersättaren måste vara någon annan.", ["substitute_user_id"])
    if self.ends_on < self.starts_on:
      ctx.add("Sista dagen kan inte ligga före den första.", ["ends_on"])
    if not days_between_iso(self.starts_on, self.ends_on) <= ATTEST_SUBSTITUTE_MAX_DAYS:
      ctx.add("En ersättare gäller som längst ett år.", ["ends_on"])
    ctx.done()
    return self


class AttestMailPreferenceBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  enabled: ZBool


class AttestRejectBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  comment: Annotated[ZString, max_len(ATTEST_COMMENT_MAX)] | None = None


class AttestDecisionBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  decision: Literal["approve", "reject"]
  comment: Annotated[ZString, max_len(ATTEST_COMMENT_MAX)] | None = None


class AttestBatchDecisionInput(ZodModel):
  model_config = ConfigDict(extra="forbid")

  invoice_id: Uuid
  decision: Literal["approve", "reject"]
  comment: Annotated[ZString, max_len(ATTEST_COMMENT_MAX)] | None = None


class AttestBatchDecisionsBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  decisions: Annotated[list[AttestBatchDecisionInput], min_len(1), max_len(ATTEST_BATCH_MAX_INVOICES)]
