"""The retag request of the machine doors and the params of a staged retag (port of
src/lib/pending-operations/schemas/retag-line-dimensions.ts). The staging tool and the commit both validate with it, so a row written
straight to pending_operations.params is held to the same shape; the retag itself re-checks each line."""

from typing import Annotated, Any, get_args

from pydantic import AfterValidator, ConfigDict

from api.common.api_schemas._shared import literal_or
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len, refine, run_checks, trim, uuid
from api.dimensions.resolver import DimensionCodeSchema, DimensionKeySchema
from api.dimensions.retag_service import RetagMode

# Keeps the approval preview reviewable by a human and bounds the per-line loop at commit.
RETAG_MAX_LINES = 500


def _code(value: str) -> str:
  return run_checks(value, *get_args(DimensionCodeSchema.__value__)[1:])


def _names_a_pair(bag: dict[str, Any]) -> bool:
  return len(bag) > 0


class RetagRequest(ZodModel):
  """RETAG_REQUEST_SHAPE: which lines, which pairs, and why."""

  line_ids: Annotated[
    list[Annotated[ZString, uuid("line_ids must contain journal_entry_lines UUIDs")]],
    min_len(1, "line_ids must contain at least one line"),
    max_len(RETAG_MAX_LINES, f"line_ids is capped at {RETAG_MAX_LINES} lines per operation"),
  ]
  # Stricter than the dashboard's routes, which take {} for "no dimensions": a machine removes a dimension by naming it.
  dimensions: Annotated[
    dict[DimensionKeySchema, Annotated[ZString, AfterValidator(literal_or(_code))]],
    refine(_names_a_pair, 'dimensions must contain at least one {sie_dim_no: code} pair; an empty code removes that dimension, e.g. {"6": ""}'),
  ]
  reason: Annotated[
    ZString,
    trim(),
    min_len(3, "Ange en anledning till ändringen (minst 3 tecken)"),
    max_len(500, "reason is capped at 500 characters"),
  ]


class RetagLineDimensionsParamsSchema(RetagRequest):
  model_config = ConfigDict(extra="forbid")

  # Rows staged before the mode existed were previewed and approved as a replace.
  mode: RetagMode = "replace"
  # How the lines were selected, for the approval preview only: the commit acts on line_ids.
  filter_summary: Annotated[ZString, max_len(500)] = OMIT
