"""The v1 REST door of an operation (src/lib/operations/v1.ts). Only v1OutcomeResponse is ported, by agent.api.07 for its tests; the
handler with its stage mode, pinned previews and unattended ceiling is agent.api.11's."""

from fastapi import Response

from api.common.logger import Logger
from api.operations.types import OperationOutcome
from api.public_v1 import service as public_v1


async def v1_outcome_response(outcome: OperationOutcome, *, request_id: str, log: Logger) -> Response:
  """v1OutcomeResponse: an outcome in the v1 envelope, 201 for a created row, 200 otherwise, the dry-run envelope for a preview and the
  error envelope for a failure."""
  if not outcome.ok:
    if outcome.error:
      return await public_v1.v1_error_response(outcome.error, log, request_id=request_id)
    assert outcome.code is not None
    # A sentence in both languages is the answer's message. A Swedish one alone stays under details.reason: beside the registry's
    # message_en it would say something else than its English.
    both = bool(outcome.message_sv and outcome.message_en)
    return await public_v1.v1_error_response_from_code(
      outcome.code,
      log,
      request_id=request_id,
      details={**(outcome.details or {}), "reason": outcome.message_sv} if outcome.message_sv else outcome.details,
      message_sv=outcome.message_sv if both else None,
      message_en=outcome.message_en if both else None,
      remediation=outcome.remediation or None,
    )
  if outcome.dry_run:
    return public_v1.dry_run_preview(outcome.preview, request_id=request_id, log=log)
  return public_v1.ok(outcome.data, request_id=request_id, status=201 if outcome.created else 200, warnings=outcome.warnings or None)
