# ruff: noqa: E501 (the operations' prose, verbatim)
"""Retagging posted lines and reading their retag history, over the API (port of src/lib/operations/dimension-retag.ts).

dimensions.retag-lines is v1 only: gnubok_tag_journal_lines already selects the lines by a filter, stages, and runs the same
api.dimensions.retag_service at approval. Both take the same request fields (RetagRequest) and the same merge/replace semantics; the
API default is merge, as in the workbench. dimensions.retag-log reads dimension_retag_log."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from api.agent.pending.schemas.retag_line_dimensions import RetagRequest
from api.common.zod import OMIT, ZBool, ZCoerceInt, ZInt, ZodModel, ZString, gte, lte, uuid
from api.dimensions.retag_log import list_dimension_retag_log
from api.dimensions.retag_service import RetagFailureReason, RetagMode, no_line_retagged_message, retag_lines
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome

type _Uuid = Annotated[ZString, uuid()]
_Reason = Annotated[
  RetagFailureReason,
  Field(description="period_closed, period_locked and company_lock_date: the verifikat is behind a lock; refused: the retag path said no (error says why)."),
]


class RetagLinesInput(RetagRequest):
  model_config = ConfigDict(extra="forbid")

  mode: Annotated[RetagMode, Field(description="merge (default) keeps each line's other dimensions; replace makes its tags exactly `dimensions`.")] = "merge"


class FailureGroupOutput(ZodModel):
  reason: _Reason
  lines: Annotated[ZInt, Field(description="How many lines were refused for this reason.")]
  message: Annotated[ZString, Field(description="The refusal (Swedish).")]
  date_from: Annotated[ZString, Field(description="First verifikat date among them.")] = OMIT
  date_to: Annotated[ZString, Field(description="Last verifikat date among them.")] = OMIT


class LineFailureOutput(ZodModel):
  line_id: _Uuid
  error: Annotated[ZString, Field(description="Why the line was refused (Swedish).")]
  reason: _Reason
  entry_date: Annotated[ZString, Field(description="The date of the line's verifikat.")] = OMIT


class RetaggedLinesOutput(ZodModel):
  # No line retagged is not a 200: it answers 400 DIMENSION_RETAG_FAILED.
  outcome: Annotated[
    Literal["complete", "partial"],
    Field(description="complete: every line carries the tags. partial: some lines were refused and left as they were."),
  ]
  retagged: Annotated[ZInt, Field(description="Lines whose tags changed.")]
  unchanged: Annotated[ZInt, Field(description="Lines that already carried the resulting tags.")]
  failed_count: ZInt
  failed_by_reason: Annotated[list[FailureGroupOutput], Field(description="Every refused line, counted per reason.")]
  failed: list[LineFailureOutput]
  mode: RetagMode


class RetagLogInput(ZodModel):
  journal_entry_id: Annotated[_Uuid, Field(description="Only changes to lines of this verifikat.")] = OMIT
  line_id: Annotated[_Uuid, Field(description="Only changes to this line.")] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200), Field(description="Page size, 1-200 (default 50).")] = 50
  offset: Annotated[ZCoerceInt, gte(0), Field(description="Rows to skip (next_offset of the previous page).")] = 0


class RetagLogRowOutput(ZodModel):
  retag_log_id: _Uuid
  journal_entry_id: _Uuid
  line_id: _Uuid
  old_dimensions: dict[ZString, ZString]
  new_dimensions: dict[ZString, ZString]
  actor: Annotated[_Uuid | None, Field(description="The user the retag was made as.")]
  reason: ZString
  created_at: ZString


class RetagLogOutput(ZodModel):
  entries: list[RetagLogRowOutput]
  count: ZInt
  total_count: ZInt
  has_more: ZBool
  next_offset: ZInt = OMIT


async def _retag(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await retag_lines(ctx, input_["line_ids"], input_["dimensions"], input_["mode"], input_["reason"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  result = outcome.data
  refused = {"failed_count": len(result["failed"]), "failed_by_reason": result["failed_by_reason"], "failed": result["failed"]}
  if result["outcome"] == "none":
    return OperationOutcome(ok=False, code="DIMENSION_RETAG_FAILED", message_sv=no_line_retagged_message(result), details=refused)
  answer = {"outcome": result["outcome"], "retagged": result["retagged"], "unchanged": result["unchanged"], **refused, "mode": input_["mode"]}
  return OperationOutcome(ok=True, data=answer)


async def _retag_log(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await list_dimension_retag_log(
    ctx, {"journal_entry_id": input_.get("journal_entry_id"), "line_id": input_.get("line_id"), "limit": input_["limit"], "offset": input_["offset"]}
  )


_META = {"request_id": "req_…", "api_version": "2026-05-12"}

DIMENSIONS_RETAG_LINES = Operation(
  id="dimensions.retag-lines",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Change or remove the dimension tags (kostnadsställe, projekt) on posted journal lines.",
    description="Sets or removes dimension tags on lines of posted verifikat, the one thing about a posted line that may change: amounts, accounts and texts never do. mode merge (default) sets the pairs in `dimensions` and keeps every other dimension the line carries; replace makes the line's tags exactly `dimensions`. An empty code removes that dimension: {\"6\": \"\"} takes the project off. Each line is its own transaction through the audited retag path, which writes an immutable before/after row with the reason (GET /dimensions/retag-log) and refuses a line in a closed or locked period, on or before the bookkeeping lock date, on a draft, or with a code that is not an active registry value. A call where some lines were refused answers 200 with outcome partial: failed_by_reason counts the refused lines per reason and failed lists them. Idempotent. Dry-runnable: the dry run shows each line's tags before and after, and names the lines the commit will refuse (blocked_lines, blocked_by_reason, taggable_lines).",
    use_when="Posted lines lack a project or cost centre, or carry the wrong one, and you know the line ids (lines[].id of GET /journal-entries/{id}).",
    do_not_use_for="Changing amounts, accounts or dates (a rättelse: POST /journal-entries/{id}/correct), or tagging lines of a draft (edit the draft).",
    pitfalls=(
      "Codes are STRINGS keyed by sie_dim_no: {\"6\": \"P001\"}, and each must be an active value in the registry (GET /dimensions).",
      "merge keeps the line's other tags, and those must still be active registry values too: a line carrying an archived code is refused until the code is reactivated or replace is used.",
      "At most 500 line ids per call; the reason (3-500 characters) is stored per line.",
      "A dimension the line's account requires (an account rule) is never removed: the line is refused and listed in failed.",
      "A 200 is not every line tagged: read outcome. partial means lines were left untagged, counted per reason in failed_by_reason (a closed or locked period, the lock date). When every line is refused the call answers 400 DIMENSION_RETAG_FAILED with details.failed.",
    ),
    example={
      "request": {"dimensions": {"6": "P001"}, "line_ids": ["9f1c…", "9f1d…"], "reason": "Projektet saknades på fakturan"},
      "response": {
        "data": {"failed": [], "failed_by_reason": [], "failed_count": 0, "mode": "merge", "outcome": "complete", "retagged": 2, "unchanged": 0},
        "meta": _META,
      },
    },
  ),
  input=RetagLinesInput,
  output=RetaggedLinesOutput,
  error_codes=("DIMENSION_RETAG_FAILED",),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/dimensions/retag"),
  run=_retag,
)

DIMENSIONS_RETAG_LOG = Operation(
  id="dimensions.retag-log",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read the history of dimension tag changes on posted lines, newest first.",
    description="The immutable trail behind every retag of a posted line: the tags before and after, who made the change, when and why. Filter by journal_entry_id and/or line_id, or read the whole company's history. The log outlives its lines (an undone SIE import deletes the verifikat, not the history). Paged with limit and offset: total_count, has_more and next_offset say what is left.",
    use_when="Explaining why a line carries its project or cost centre, or auditing who changed dimension tags on booked history.",
    do_not_use_for="Rättelser of amounts, accounts or texts (GET /journal-entries/{id}/rattelse-log) or the company-wide change history (GET /audit-trail).",
    pitfalls=(
      "An id of another company matches nothing: the answer is an empty page, not a 404.",
      "Tags set when the line was booked are not here: only later changes are.",
    ),
    example={
      "response": {
        "data": {
          "count": 1,
          "entries": [
            {
              "actor": "9d2b…",
              "created_at": "2026-09-28T09:14:00Z",
              "journal_entry_id": "7b3a…",
              "line_id": "9f1c…",
              "new_dimensions": {"1": "KS01", "6": "P001"},
              "old_dimensions": {"1": "KS01"},
              "reason": "Projektet saknades på fakturan",
              "retag_log_id": "1c2d…",
            }
          ],
          "has_more": False,
          "total_count": 1,
        },
        "meta": _META,
      }
    },
  ),
  input=RetagLogInput,
  output=RetagLogOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/dimensions/retag-log"),
  mcp=OperationMcpBinding(
    name="gnubok_list_dimension_retag_log",
    title="Dimension Retag Log",
    description="Read who changed the dimension tags (kostnadsställe, projekt) on posted lines, when, why, and the tags before and after, newest first. Filter by journal_entry_id or line_id; paged with offset.",
    keywords=(
      "omtaggning",
      "dimensionshistorik",
      "ändrade dimensioner",
      "vem taggade om",
      "retag",
    ),
  ),
  run=_retag_log,
)

DIMENSION_RETAG_OPERATIONS: tuple[Operation, ...] = (DIMENSIONS_RETAG_LINES, DIMENSIONS_RETAG_LOG)
