"""Query validation with the TS 400 shape (early part of lib/api/validate.ts: validateQuery; the rest arrives with
platform.api.03).

    400 {"error": "Invalid query parameters", "type": "validation_error", "errors": [{field, message, code}]}
"""

from typing import Any

import structlog
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import QueryParams

from api.logging import Logger

log: Logger = structlog.get_logger()


class QueryValidationFailed(Exception):
  def __init__(self, response: JSONResponse) -> None:
    super().__init__("Invalid query parameters")
    self.response = response


def _issues(error: ValidationError) -> list[dict[str, Any]]:
  return [{"field": ".".join(str(part) for part in issue["loc"]), "message": issue["msg"], "code": issue["type"]} for issue in error.errors()]


def validate_query[M: BaseModel](params: QueryParams, model: type[M], *, operation: str | None = None) -> M:
  """Object.fromEntries(searchParams): the last value of a repeated key wins. Raises QueryValidationFailed carrying
  the 400 response."""
  raw = dict(params.items())
  try:
    return model.model_validate(raw)
  except ValidationError as e:
    errors = _issues(e)
    log.warning("query validation failed", operation=operation, issueCount=len(errors), fields=[err["field"] for err in errors])
    raise QueryValidationFailed(JSONResponse({"error": "Invalid query parameters", "type": "validation_error", "errors": errors}, status_code=400)) from e
