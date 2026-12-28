"""Report routes (ports of src/app/api/reports/**), mounted at their paths minus /api. The routes register on this router
from their own modules, which api.py imports."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.common.error_messages import UNDEFINED, get_error_message
from api.common.errors import error_response_from_code
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext

router = APIRouter(tags=["reports"])


def search_param(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of a repeated key (Starlette's QueryParams.get returns the last)."""
  values = request.query_params.getlist(name)
  return values[0] if values else None


def data_response(data: Any) -> JSONResponse:
  return JSONResponse({"data": to_js_value(data)})


def plain_error(message: str, status_code: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


def user_error(error: Exception) -> JSONResponse:
  """`{ error: getUserErrorMessage(error) }` with 500: an undefined message drops the key, as JSON.stringify did."""
  message = get_error_message(error)
  return JSONResponse({} if message is UNDEFINED else {"error": message}, status_code=500)


def refused(ctx: RouteContext, code: str, **kwargs: Any) -> JSONResponse:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id, **kwargs)
