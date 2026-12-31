"""The params of a staged arkiv_propose_fact (src/lib/pending-operations/schemas/arkiv-propose-fact.ts, agent.api.13), ported ahead
for arkiv's commit of it (an owner value, RULINGS 1; pinned to the TS by tests/parity/arkiv). An agent proposes a company
fact with its evidence (gnubok_propose_fact); the person who approves becomes approved_by on the recorded fact. The
predicate must be in the controlled vocabulary (api.arkiv.predicates), checked by the commit, not by this shape."""

from typing import Annotated, Any, Literal

from pydantic import AfterValidator

from api.common.api_schemas._shared import IsoDate
from api.common.js_error import is_number
from api.common.zod import ZInt, ZodModel, ZString, gte, js_trim, max_len, min_len, regex, run_checks, trim, union_branch, uuid, zod_issue


@union_branch
def _text_or_number(value: Any) -> Any:
  if isinstance(value, str):
    return run_checks(js_trim(value), min_len(1), max_len(2000))
  if is_number(value):
    return value
  raise zod_issue("invalid_union", "Invalid input")


class ArkivProposeFactEvidence(ZodModel):
  document_id: Annotated[ZString, uuid()]
  page: Annotated[ZInt, gte(1)] | None = None
  quote: Annotated[ZString, max_len(300)] | None = None


class ArkivProposeFactParams(ZodModel):
  subject_kind: Literal["company", "agreement", "party"]
  subject_id: Annotated[ZString, uuid()]
  predicate: Annotated[ZString, regex(r"^[a-z][a-z0-9_]{1,63}$")]
  value: Annotated[Any, AfterValidator(_text_or_number)]
  valid_from: IsoDate | None = None
  valid_to: IsoDate | None = None
  rationale: Annotated[ZString, trim(), min_len(1), max_len(1000)]
  evidence: ArkivProposeFactEvidence | None = None
